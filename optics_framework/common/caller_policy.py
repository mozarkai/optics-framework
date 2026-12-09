"""What a remote caller (``Config.remote_caller``: ``optics serve``, HTTP MCP) may make the server touch."""
from collections.abc import Iterator
import fnmatch
import ipaddress
import os
import socket
import sys
from typing import Any
from urllib.parse import urlsplit

import requests
import urllib3

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback

# Schemes that open resources of the machine running the browser rather than a web page.
_LOCAL_RESOURCE_SCHEMES = frozenset({
    "file", "view-source", "about", "chrome", "chrome-untrusted", "chrome-extension", "edge",
    "devtools", "filesystem", "resource", "jar", "moz-extension",
})

ENV_API_ALLOWED_HOSTS = "OPTICS_API_ALLOWED_HOSTS"
_ALLOWED_API_SCHEMES = frozenset({"http", "https"})
_BLOCKED_METADATA_HOSTS = frozenset({
    "localhost", "metadata", "metadata.google.internal", "metadata.goog",
    "instance-data", "instance-data.ec2.internal",
})
_NAT64_WELL_KNOWN_PREFIX = ipaddress.IPv6Network("64:ff9b::/96")


def _is_remote(config: Any) -> bool:
    return getattr(config, "remote_caller", False) is True


def refuse_server_read(config: Any, what: str) -> None:
    """Refuse a read of the server's files or environment when the caller is remote."""
    if _is_remote(config):
        raise OpticsError(Code.E0501, f"{what} reads the server's files or environment; a remote session must send the data itself")


def refuse_host_clipboard(config: Any, driver: Any) -> None:
    """Refuse a remote caller the clipboard of a headed browser: it is the server machine's own, secrets included.

    A fallback chain is checked whole, since a call that fails on one driver moves on to the next."""
    drivers = driver.instances if isinstance(driver, InstanceFallback) else [driver]
    if _is_remote(config) and any(each.uses_host_clipboard() for each in drivers):
        raise OpticsError(
            Code.E0501,
            "A remote session cannot use the clipboard of a headed browser, which is the server's own; run it headless",
        )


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


def _parse_port(text: str, entry: str, *, env_var: str = ENV_API_ALLOWED_HOSTS) -> int:
    try:
        port = int(text)
    except ValueError as exc:
        raise OpticsError(Code.E0501, f"{env_var} entry '{entry}' has an invalid port") from exc
    if not 1 <= port <= 65535:
        raise OpticsError(Code.E0501, f"{env_var} entry '{entry}' port must be between 1 and 65535")
    return port


def _split_allowed_host_port(entry: str, *, env_var: str = ENV_API_ALLOWED_HOSTS) -> tuple[str, int | None]:
    if entry.startswith("["):
        host, sep, rest = entry[1:].partition("]")
        if not sep or not host:
            raise OpticsError(Code.E0501, f"{env_var} entry '{entry}' has an invalid IPv6 host")
        if rest:
            if not rest.startswith(":"):
                raise OpticsError(Code.E0501, f"{env_var} entry '{entry}' has an invalid port")
            return host, _parse_port(rest[1:], entry, env_var=env_var)
        return host, None
    if entry.count(":") == 1:
        host, port_text = entry.rsplit(":", 1)
        return host, _parse_port(port_text, entry, env_var=env_var)
    return entry, None


def _parse_allowed_entry(raw: str) -> tuple[str, int | None]:
    entry = raw.strip().lower()
    host, port = _split_allowed_host_port(entry)
    host = host.rstrip(".")
    if not host or "/" in host:
        raise OpticsError(Code.E0501, f"{ENV_API_ALLOWED_HOSTS} entry '{raw.strip()}' must be a host or host:port")
    if "*" in host:
        labels = host[2:].split(".") if host.startswith("*.") else []
        if "*" in host[2:] or len(labels) < 2 or not all(labels):
            raise OpticsError(
                Code.E0501,
                f"{ENV_API_ALLOWED_HOSTS} wildcards must keep a domain, such as '*.example.com': {raw.strip()}",
            )
    return host, port


def api_allowed_hosts() -> list[tuple[str, int | None]]:
    """Operator-allowed outbound API hosts from ``OPTICS_API_ALLOWED_HOSTS`` (comma-separated host or host:port)."""
    raw = os.environ.get(ENV_API_ALLOWED_HOSTS, "")
    return [_parse_allowed_entry(item) for item in raw.split(",") if item.strip()]


def _entry_matches(host: str, port: int, pattern: str, allowed_port: int | None) -> bool:
    if allowed_port is not None and allowed_port != port:
        return False
    if pattern.startswith("*."):
        suffix = pattern[1:]
        return host.endswith(suffix) and len(host) > len(suffix)
    return host == pattern


def _ipv4_inside(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """The IPv4 address that an IPv4-mapped or NAT64 IPv6 address connects to, else ``ip``."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return ip.ipv4_mapped
        if ip in _NAT64_WELL_KNOWN_PREFIX:
            return ipaddress.IPv4Address(ip.packed[-4:])
    return ip


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    ip = _ipv4_inside(ip)
    return not ip.is_global or ip.is_multicast


def _refuse_noncanonical_ipv4(host: str) -> None:
    """Refuse octal, hex, short or integer IPv4 forms (e.g. ``0177.0.0.1``, ``2130706433``, ``127.1``) that resolvers parse inconsistently."""
    try:
        canonical = str(ipaddress.IPv4Address(socket.inet_aton(host)))
    except OSError:
        return
    if host != canonical:
        raise OpticsError(Code.E0501, f"A remote session API request cannot use non-canonical IPv4 host '{host}'")


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def url_origin(url: str) -> tuple[str, str, int] | None:
    """``(scheme, host, port)`` of an HTTP(S) URL for cross-origin redirect checks, else ``None``."""
    if not isinstance(url, str):
        return None
    try:
        parsed = urllib3.util.parse_url(url.strip())
    except ValueError:
        return None
    if parsed.scheme not in _ALLOWED_API_SCHEMES or not parsed.host:
        return None
    default_port = 443 if parsed.scheme == "https" else 80
    port = default_port if parsed.port is None else parsed.port
    return parsed.scheme, parsed.host.strip("[]").rstrip(".").lower(), port


def _parse_api_target(url: str) -> tuple[str, int]:
    if not isinstance(url, str) or _has_control_chars(url):
        raise OpticsError(Code.E0501, "A remote session API request must use a valid http(s) URL")
    origin = url_origin(url)
    if origin is None:
        raise OpticsError(Code.E0501, "A remote session API request must use an http(s) URL with a host")
    _, host, port = origin
    if not host or "%" in host:
        raise OpticsError(Code.E0501, "A remote session API request has an invalid target host")
    _refuse_noncanonical_ipv4(host)
    return host, port


def _resolve_target_ips(host: str, port: int) -> tuple[str, ...]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise OpticsError(Code.E0501, f"A remote session cannot resolve API target host '{host}'") from exc
    addresses = tuple(dict.fromkeys(str(info[4][0]).split("%", 1)[0] for info in infos if info[4]))
    if not addresses:
        raise OpticsError(Code.E0501, f"A remote session cannot resolve API target host '{host}'")
    return addresses


def refuse_private_target(config: Any, url: str) -> tuple[str, ...]:
    """Refuse an outbound API target on loopback, link-local, private, reserved or metadata addresses for remote callers.

    Returns the verified IP addresses to pin the connection to (preventing DNS rebinding), or ``()`` when the caller
    is local or the target host is explicitly allowlisted via ``OPTICS_API_ALLOWED_HOSTS``.
    """
    if not _is_remote(config):
        return ()
    host, port = _parse_api_target(url)
    if any(_entry_matches(host, port, pattern, allowed_port) for pattern, allowed_port in api_allowed_hosts()):
        return ()
    if host in _BLOCKED_METADATA_HOSTS or host.endswith(".localhost"):
        raise OpticsError(
            Code.E0501,
            f"A remote session cannot send API requests to '{host}'; set {ENV_API_ALLOWED_HOSTS} to allow specific hosts",
        )
    addresses = _resolve_target_ips(host, port)
    for addr in addresses:
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError as exc:
            raise OpticsError(Code.E0501, f"A remote session cannot verify API target address for '{host}'") from exc
        if _is_blocked_ip(ip):
            raise OpticsError(
                Code.E0501,
                f"A remote session cannot send API requests to private or internal host '{host}'; "
                f"set {ENV_API_ALLOWED_HOSTS} to allow specific hosts",
            )
    return addresses


def _connect_pinned(conn: urllib3.connection.HTTPConnection, addresses: tuple[str, ...]) -> socket.socket:
    """Open a TCP socket to one of the pre-verified IPs without re-resolving DNS."""
    last_err: Exception | None = None
    for addr in addresses:
        try:
            sock = urllib3.util.connection.create_connection(
                (addr, conn.port),
                conn.timeout,
                source_address=conn.source_address,
                socket_options=conn.socket_options,
            )
            sys.audit("http.client.connect", conn, conn.host, conn.port)
            return sock
        except socket.timeout as exc:
            err = urllib3.exceptions.ConnectTimeoutError(
                conn, f"Connection to {conn.host} timed out. (connect timeout={conn.timeout})"
            )
            err.__cause__ = exc
            last_err = err
        except OSError as exc:
            err = urllib3.exceptions.NewConnectionError(conn, f"Failed to establish a new connection: {exc}")
            err.__cause__ = exc
            last_err = err
    if last_err is not None:
        raise last_err
    raise urllib3.exceptions.NewConnectionError(conn, "No verified target addresses")


class _PinnedAdapter(requests.adapters.HTTPAdapter):
    """HTTPAdapter whose connections dial only pre-verified IPs while keeping Host and TLS SNI intact."""

    def __init__(self, addresses: tuple[str, ...]) -> None:
        self._addresses = addresses
        super().__init__(pool_connections=1, pool_maxsize=1)

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        addresses = self._addresses

        class _PinnedHTTPConnection(urllib3.connection.HTTPConnection):
            def _new_conn(self):
                return _connect_pinned(self, addresses)

        class _PinnedHTTPSConnection(urllib3.connection.HTTPSConnection):
            def _new_conn(self):
                return _connect_pinned(self, addresses)

        class _PinnedHTTPPool(urllib3.connectionpool.HTTPConnectionPool):
            ConnectionCls = _PinnedHTTPConnection

        class _PinnedHTTPSPool(urllib3.connectionpool.HTTPSConnectionPool):
            ConnectionCls = _PinnedHTTPSConnection

        self.poolmanager = urllib3.PoolManager(num_pools=connections, maxsize=maxsize, block=block, **pool_kwargs)
        self.poolmanager.pool_classes_by_scheme = {"http": _PinnedHTTPPool, "https": _PinnedHTTPSPool}


def open_api_session(config: Any, addresses: tuple[str, ...], cookies: requests.cookies.RequestsCookieJar) -> requests.Session:
    """Create a per-hop ``requests.Session`` that disables server env leakage and pins verified IPs for remote callers."""
    session = requests.Session()
    session.trust_env = not _is_remote(config)
    session.cookies = cookies
    if addresses:
        adapter = _PinnedAdapter(addresses)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
    return session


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
    host_part, port_part = _split_allowed_host_port(pat, env_var=ENV_TN3270_ALLOWED_HOSTS)
    return host_part.rstrip("."), port_part


def _is_ip_pattern(pat_host: str) -> bool:
    try:
        ipaddress.ip_network(pat_host, strict=False)
        return True
    except ValueError:
        return False


def _host_matches_pattern(host: str, pat_host: str) -> bool:
    host_norm = host.rstrip(".")
    pat_norm = pat_host.rstrip(".")
    if not host_norm or not pat_norm:
        return False
    try:
        address = ipaddress.ip_address(host_norm)
        network = ipaddress.ip_network(pat_norm, strict=False)
    except ValueError:
        return fnmatch.fnmatchcase(host_norm.casefold(), pat_norm.casefold())
    # A v4 address and a v6 network raise on membership, so a rule of the other family simply does not match.
    return address.version == network.version and address in network


def _pattern_matches_target(host: str, port: int, pattern: str) -> bool:
    pat_host, pat_port = _split_pattern(pattern)
    if not pat_host or (pat_port is not None and pat_port != port):
        return False
    return _host_matches_pattern(host, pat_host)


def _ip_in_pattern(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, pat_host: str) -> bool:
    try:
        network = ipaddress.ip_network(pat_host, strict=False)
    except ValueError:
        return False
    return ip.version == network.version and ip in network


def _ip_explicitly_allowed(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, port: int, patterns: list[str]) -> bool:
    for pat in patterns:
        pat_host, pat_port = _split_pattern(pat)
        if pat_port is not None and pat_port != port:
            continue
        if _ip_in_pattern(ip, pat_host):
            return True
        if ip.is_loopback and pat_host.casefold() == "localhost":
            return True
    return False


def _validate_resolved_ip(
    raw_addr: str, host: str, port: int, patterns: list[str], ip_only_allowlist: bool
) -> None:
    original = ipaddress.ip_address(raw_addr.split("%", 1)[0])
    ip = _ipv4_inside(original)
    # An operator may write the same address in either form (::ffff:192.0.2.10 or 192.0.2.10), so both are matched.
    forms = (ip,) if ip == original else (ip, original)
    is_restricted = ip.is_link_local or ip.is_loopback or ip.is_unspecified or ip.is_multicast
    if ip.is_multicast or (is_restricted and not any(_ip_explicitly_allowed(form, port, patterns) for form in forms)):
        raise OpticsError(
            Code.E0501, f"tn3270: resolved address '{raw_addr}' for '{host}' is blocked for remote callers.", hint=_ALLOWED_HOSTS_HINT
        )
    if ip_only_allowlist and not any(_pattern_matches_target(str(form), port, p) for form in forms for p in patterns):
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


def _parse_tn3270_port(port: Any) -> int:
    if isinstance(port, (bool, float)):
        raise OpticsError(
            Code.E0501, f"tn3270 port must be an integer between 1 and 65535, got {port!r}.", hint=_URL_HINT
        )
    if isinstance(port, int):
        resolved = port
    elif isinstance(port, str) and port.strip().isascii() and port.strip().isdigit():
        resolved = int(port.strip())
    else:
        raise OpticsError(
            Code.E0501, f"tn3270 port must be an integer between 1 and 65535, got {port!r}.", hint=_URL_HINT
        )
    if not 1 <= resolved <= 65535:
        raise OpticsError(
            Code.E0501, f"tn3270 port must be between 1 and 65535, got {resolved}.", hint=_URL_HINT
        )
    return resolved


def _url_endpoint_overrides(url: str, host: str, port: Any, use_tls: bool) -> tuple[str, Any, bool]:
    try:
        parts = urlsplit(url.strip())
    except ValueError as exc:
        raise OpticsError(Code.E0501, f"tn3270 URL is not valid: '{url}'.", cause=exc, hint=_URL_HINT) from exc
    scheme = parts.scheme.lower()
    if scheme not in ("tn3270", "tn3270s"):
        raise OpticsError(Code.E0501, f"tn3270 URL must use tn3270:// or tn3270s://, got '{url}'.", hint=_URL_HINT)
    try:
        url_port = parts.port
    except ValueError as exc:
        raise OpticsError(Code.E0501, f"tn3270 URL has an invalid port: '{url}'.", cause=exc, hint=_URL_HINT) from exc
    if url_port is not None and not 1 <= url_port <= 65535:
        raise OpticsError(Code.E0501, f"tn3270 URL has an invalid port: '{url}'.", hint=_URL_HINT)
    return parts.hostname or host, (port if url_port is None else url_port), (scheme == "tn3270s" or use_tls)


def parse_tn3270_target(url: str | None, capabilities: dict[str, Any]) -> tuple[str, int, bool]:
    """Parse ``(host, port, use_tls)`` from a ``tn3270://`` URL or capabilities."""
    use_tls = _parse_bool(capabilities.get("use_tls"), False, "use_tls")
    host = str(capabilities.get("host") or "").strip()
    port = capabilities.get("port")
    if url:
        host, port, use_tls = _url_endpoint_overrides(url, host, port, use_tls)
    if not host.rstrip("."):
        raise OpticsError(Code.E0501, "tn3270 requires either url (tn3270://host:port) or capabilities.host.", hint=_URL_HINT)
    default_port = 992 if use_tls else 23
    resolved_port = default_port if port is None else _parse_tn3270_port(port)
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
