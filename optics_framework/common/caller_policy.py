"""What a remote caller (``Config.remote_caller``: ``optics serve``, HTTP MCP) may make the server touch."""
import asyncio
from collections.abc import Iterator
from contextlib import suppress
import fnmatch
import ipaddress
import os
import socket
import struct
import sys
import threading
from typing import Any
from urllib.parse import urlsplit, urlunsplit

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
ENV_DRIVER_ALLOWED_HOSTS = "OPTICS_DRIVER_ALLOWED_HOSTS"
ENV_BROWSER_ALLOWED_HOSTS = "OPTICS_BROWSER_ALLOWED_HOSTS"
_ALLOWED_API_SCHEMES = frozenset({"http", "https"})
_WS_ONLY_SCHEMES = frozenset({"ws", "wss"})
_ALLOWED_WS_SCHEMES = _ALLOWED_API_SCHEMES | _WS_ONLY_SCHEMES
_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443}
_BLOCKED_METADATA_HOSTS = frozenset({
    "localhost", "metadata", "metadata.google.internal", "metadata.goog",
    "instance-data", "instance-data.ec2.internal",
})
_NAT64_WELL_KNOWN_PREFIX = ipaddress.IPv6Network("64:ff9b::/96")


class _RemoteFlag:
    remote_caller = True


_REMOTE_CONFIG = _RemoteFlag()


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


def refuse_unscoped_logs(config: Any, driver: Any) -> bool:
    """Refuse a remote caller a log source that holds other apps' or tabs' lines; return whether to read its own lines only.

    A fallback chain is checked whole, since a read the first driver refuses moves on to the next."""
    if not _is_remote(config):
        return False
    drivers = driver.instances if isinstance(driver, InstanceFallback) else [driver]
    for each in drivers:
        if each.supports("read_logs") and (reason := each.unscoped_logs()):
            raise OpticsError(
                Code.E0501,
                f"A remote session reads only the logs of its own app or browser; {reason}",
                hint="Read these logs from a project run (optics execute) or a local stdio MCP server.",
            )
    return True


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


def _parse_port(text: str, entry: str, env_var: str = ENV_API_ALLOWED_HOSTS) -> int:
    try:
        port = int(text)
    except ValueError as exc:
        raise OpticsError(Code.E0501, f"{env_var} entry '{entry}' has an invalid port") from exc
    if not 1 <= port <= 65535:
        raise OpticsError(Code.E0501, f"{env_var} entry '{entry}' port must be between 1 and 65535")
    return port


def _split_allowed_host_port(entry: str, env_var: str = ENV_API_ALLOWED_HOSTS) -> tuple[str, int | None]:
    if entry.startswith("["):
        host, sep, rest = entry[1:].partition("]")
        if not sep or not host:
            raise OpticsError(Code.E0501, f"{env_var} entry '{entry}' has an invalid IPv6 host")
        if rest:
            if not rest.startswith(":"):
                raise OpticsError(Code.E0501, f"{env_var} entry '{entry}' has an invalid port")
            return host, _parse_port(rest[1:], entry, env_var)
        return host, None
    if entry.count(":") == 1:
        host, port_text = entry.rsplit(":", 1)
        return host, _parse_port(port_text, entry, env_var)
    return entry, None


def _parse_allowed_entry(raw: str, env_var: str = ENV_API_ALLOWED_HOSTS) -> tuple[str, int | None]:
    entry = raw.strip().lower()
    host, port = _split_allowed_host_port(entry, env_var)
    host = host.rstrip(".")
    if not host or "/" in host:
        raise OpticsError(Code.E0501, f"{env_var} entry '{raw.strip()}' must be a host or host:port")
    if "*" in host:
        labels = host[2:].split(".") if host.startswith("*.") else []
        if "*" in host[2:] or len(labels) < 2 or not all(labels):
            raise OpticsError(
                Code.E0501,
                f"{env_var} wildcards must keep a domain, such as '*.example.com': {raw.strip()}",
            )
    return host, port


def _allowed_hosts(env_var: str) -> list[tuple[str, int | None]]:
    raw = os.environ.get(env_var, "")
    return [_parse_allowed_entry(item, env_var) for item in raw.split(",") if item.strip()]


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


def _refuse_noncanonical_ipv4(host: str, label: str = "API request") -> None:
    """Refuse octal, hex, short or integer IPv4 forms (e.g. ``0177.0.0.1``, ``2130706433``, ``127.1``) that resolvers parse inconsistently."""
    try:
        canonical = str(ipaddress.IPv4Address(socket.inet_aton(host)))
    except OSError:
        return
    if host != canonical:
        raise OpticsError(Code.E0501, f"A remote session {label} cannot use non-canonical IPv4 host '{host}'")


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def _url_origin(url: str, schemes: frozenset[str]) -> tuple[str, str, int] | None:
    if not isinstance(url, str):
        return None
    try:
        parsed = urllib3.util.parse_url(url.strip())
    except ValueError:
        return None
    scheme = (parsed.scheme or "").lower()
    if scheme not in schemes or not parsed.host:
        return None
    port = _DEFAULT_PORTS[scheme] if parsed.port is None else parsed.port
    if not 1 <= port <= 65535:
        return None
    return scheme, parsed.host.strip("[]").rstrip(".").lower(), port


def url_origin(url: str) -> tuple[str, str, int] | None:
    """``(scheme, host, port)`` of an HTTP(S) URL for cross-origin redirect checks, else ``None``."""
    return _url_origin(url, _ALLOWED_API_SCHEMES)


def _parse_target(url: str, schemes: frozenset[str], label: str) -> tuple[str, int]:
    if "ws" in schemes:
        scheme_hint = "an http(s) or ws(s)" if "http" in schemes else "a ws(s)"
    else:
        scheme_hint = "an http(s)"
    if not isinstance(url, str) or _has_control_chars(url):
        raise OpticsError(Code.E0501, f"A remote session {label} must use {scheme_hint} URL")
    origin = _url_origin(url, schemes)
    if origin is None:
        raise OpticsError(Code.E0501, f"A remote session {label} must use {scheme_hint} URL with a host")
    _, host, port = origin
    if not host or "%" in host:
        raise OpticsError(Code.E0501, f"A remote session {label} has an invalid target host")
    _refuse_noncanonical_ipv4(host, label)
    return host, port


def _resolve_target_ips(host: str, port: int, label: str = "API target") -> tuple[str, ...]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise OpticsError(Code.E0501, f"A remote session cannot resolve {label} host '{host}'") from exc
    addresses = tuple(dict.fromkeys(str(info[4][0]).split("%", 1)[0] for info in infos if info[4]))
    if not addresses:
        raise OpticsError(Code.E0501, f"A remote session cannot resolve {label} host '{host}'")
    return addresses


def _refuse_blocked_addresses(addresses: tuple[str, ...], host: str, env_var: str, label: str) -> None:
    for addr in addresses:
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError as exc:
            raise OpticsError(Code.E0501, f"A remote session cannot verify {label} address for '{host}'") from exc
        if _is_blocked_ip(ip):
            raise OpticsError(
                Code.E0501,
                f"A remote session cannot use private or internal {label} host '{host}'; "
                f"set {env_var} to allow specific hosts",
            )


def _refuse_private_host(host: str, port: int, *, env_var: str, label: str) -> tuple[str, ...]:
    host = host.strip("[]").rstrip(".").lower()
    if not host or "%" in host or _has_control_chars(host) or not 1 <= port <= 65535:
        raise OpticsError(Code.E0501, f"A remote session {label} has an invalid target host")
    _refuse_noncanonical_ipv4(host, label)
    if any(_entry_matches(host, port, pattern, allowed_port) for pattern, allowed_port in _allowed_hosts(env_var)):
        return ()
    if host in _BLOCKED_METADATA_HOSTS or host.endswith(".localhost"):
        raise OpticsError(
            Code.E0501,
            f"A remote session cannot use {label} host '{host}'; set {env_var} to allow specific hosts",
        )
    addresses = _resolve_target_ips(host, port, label)
    _refuse_blocked_addresses(addresses, host, env_var, label)
    return addresses


def _refuse_private_url(url: str, *, schemes: frozenset[str], env_var: str, label: str) -> tuple[str, ...]:
    host, port = _parse_target(url, schemes, label)
    return _refuse_private_host(host, port, env_var=env_var, label=label)


def refuse_private_navigation(config: Any, target: Any) -> tuple[str, ...]:
    """Refuse remote browser navigation to loopback, link-local, private, reserved or metadata hosts."""
    if not _is_remote(config) or not isinstance(target, str):
        return ()
    stripped = target.strip()
    if not stripped or stripped.lower() == "about:blank":
        return ()
    if stripped.startswith("//"):
        check_url = f"http:{stripped}"
    elif urlsplit(stripped).scheme.lower() in _ALLOWED_API_SCHEMES:
        check_url = stripped
    else:
        return ()
    return _refuse_private_url(
        check_url,
        schemes=_ALLOWED_API_SCHEMES,
        env_var=ENV_BROWSER_ALLOWED_HOSTS,
        label="browser navigation",
    )


# Chrome switches that point a remote session at the server's own profile or debug surface.
# ChromeDriver also accepts them without the ``--`` prefix, so they are matched dash-free.
_CHROME_PROFILE_FLAGS = frozenset({
    "user-data-dir", "profile-directory", "remote-debugging-port", "remote-debugging-pipe",
})


def refuse_private_capabilities(capabilities: dict[str, Any], *, enabled: bool = True) -> None:
    """Refuse remote session capabilities carrying private browser start URLs (e.g. Selenium ``browserURL``)."""
    if not enabled:
        return
    browser_url = capabilities.get("browserURL")
    if isinstance(browser_url, str) and browser_url.strip():
        refuse_private_navigation(_REMOTE_CONFIG, browser_url)
    _refuse_remote_chrome_options(capabilities)


def _refuse_remote_chrome_options(capabilities: dict[str, Any]) -> None:
    """Refuse browser-option blocks that name the server's profile, files or binaries.

    The Selenium driver copies ``goog:chromeOptions`` (and Edge's ``ms:edgeOptions``) into the
    browser options verbatim, so a remote caller could otherwise pick the profile the server's
    browser opens, attach to a running browser, or set where downloads land on the server.
    Plain window/headless args and ordinary prefs stay allowed.
    """
    for block in ("goog:chromeOptions", "ms:edgeOptions"):
        options = capabilities.get(block)
        refused = _refused_chrome_option(options) if isinstance(options, dict) else None
        if refused is not None:
            raise OpticsError(
                Code.E0501,
                f"{block}.{refused} cannot be set by a remote session: "
                "it names the server's browser profile, files or binaries",
            )


def _refused_chrome_option(options: dict[str, Any]) -> str | None:
    """The first restricted chromeOptions key ``options`` carries, or None when it is plain."""
    direct = next((key for key in ("binary", "debuggerAddress", "detach", "extensions") if options.get(key)), None)
    if direct is not None:
        return direct
    args = options.get("args")
    if isinstance(args, (list, tuple)) and any(
        isinstance(arg, str) and arg.split("=", 1)[0].strip().lower().lstrip("-") in _CHROME_PROFILE_FLAGS
        for arg in args
    ):
        return "args"
    return "prefs.download.default_directory" if _download_directory_is_set(options.get("prefs")) else None


def _download_directory_is_set(prefs: Any) -> bool:
    """Whether ``prefs`` sets the download directory, dotted or nested (Chrome accepts both)."""
    if not isinstance(prefs, dict):
        return False
    download = prefs.get("download")
    return bool(prefs.get("download.default_directory") or (isinstance(download, dict) and download.get("default_directory")))


def refuse_private_target(config: Any, url: str) -> tuple[str, ...]:
    """Refuse an outbound API target on loopback, link-local, private, reserved or metadata addresses for remote callers.

    Returns the verified IP addresses to pin the connection to (preventing DNS rebinding), or ``()`` when the caller
    is local or the target host is explicitly allowlisted via ``OPTICS_API_ALLOWED_HOSTS``.
    """
    if not _is_remote(config):
        return ()
    return _refuse_private_url(url, schemes=_ALLOWED_API_SCHEMES, env_var=ENV_API_ALLOWED_HOSTS, label="API request")


def refuse_remote_endpoint(name: str, url: str, *, allow_ws: bool = False) -> tuple[str, ...]:
    """Refuse a private, loopback, link-local, reserved or metadata driver/service endpoint URL for a remote caller."""
    schemes = _ALLOWED_WS_SCHEMES if allow_ws else _ALLOWED_API_SCHEMES
    return _refuse_private_url(url, schemes=schemes, env_var=ENV_DRIVER_ALLOWED_HOSTS, label=f"{name} endpoint")


def refuse_private_driver_url(config: Any, name: str, url: str, *, allow_ws: bool = False) -> tuple[str, ...]:
    """Enforce ``refuse_remote_endpoint`` only when ``config`` represents a remote caller."""
    if not _is_remote(config):
        return ()
    return refuse_remote_endpoint(name, url, allow_ws=allow_ws)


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


def _pin_pool_manager(pool: urllib3.PoolManager, addresses: tuple[str, ...]) -> urllib3.PoolManager:
    """Bind a urllib3 PoolManager's HTTP/HTTPS pools to pre-verified IPs without re-resolving DNS."""
    if not addresses:
        return pool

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

    pool.pool_classes_by_scheme = {"http": _PinnedHTTPPool, "https": _PinnedHTTPSPool}
    return pool


class _PinnedAdapter(requests.adapters.HTTPAdapter):
    """HTTPAdapter whose connections dial only pre-verified IPs while keeping Host and TLS SNI intact."""

    def __init__(self, addresses: tuple[str, ...]) -> None:
        self._addresses = addresses
        super().__init__(pool_connections=1, pool_maxsize=1)

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        pool = urllib3.PoolManager(num_pools=connections, maxsize=maxsize, block=block, **pool_kwargs)
        self.poolmanager = _pin_pool_manager(pool, self._addresses)


def remote_webdriver_connection(
    base_cls: type, url: str, addresses: tuple[str, ...], *args: Any, **kwargs: Any
) -> Any:
    """Wrap a Selenium/Appium RemoteConnection so remote callers cannot follow redirects, use server proxies or rebind DNS."""
    origin = url_origin(url)
    state = threading.local()

    class _GuardedConnection(base_cls):  # type: ignore[misc, valid-type]
        def _get_connection_manager(self):
            pool = super()._get_connection_manager()
            pool.connection_pool_kw["retries"] = urllib3.Retry(total=0, redirect=False)
            return _pin_pool_manager(pool, addresses)

        def _request(self, method, req_url, body=None):
            if getattr(state, "active", False):
                raise OpticsError(Code.E0501, "A remote driver endpoint attempted an HTTP redirect")
            if not isinstance(req_url, str) or url_origin(req_url) != origin:
                raise OpticsError(Code.E0501, "A remote driver endpoint redirected to a different host or scheme")
            state.active = True
            try:
                return super()._request(method, req_url, body=body)
            finally:
                state.active = False

    kwargs.setdefault("ignore_proxy", True)
    return _GuardedConnection(*args, **kwargs)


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


def post_remote_endpoint(
    remote_caller: bool, name: str, url: str, *, payload: dict[str, Any], timeout: int | float
) -> requests.Response:
    """POST JSON to a remote service endpoint, enforcing target policy, IP pinning and no redirects for remote callers."""
    if not remote_caller:
        return requests.post(url, json=payload, timeout=timeout)
    addresses = refuse_remote_endpoint(name, url)
    with open_api_session(_REMOTE_CONFIG, addresses, requests.cookies.RequestsCookieJar()) as session:
        return session.post(url, json=payload, timeout=timeout, allow_redirects=False)


def refuse_private_websocket(config: Any, name: str, url: str) -> tuple[str, ...]:
    """Refuse, for a remote caller, a private ws:// or wss:// URL that its driver's server handed back to connect to."""
    if not _is_remote(config):
        return ()
    return _refuse_private_url(url, schemes=_WS_ONLY_SCHEMES, env_var=ENV_DRIVER_ALLOWED_HOSTS, label=f"{name} endpoint")


def resolve_remote_cdp_url(
    config: Any, url: str, headers: dict[str, str] | None, timeout_s: float
) -> str:
    """Validate a Playwright remote URL and resolve HTTP CDP discovery with pinned IPs and no redirects for remote callers."""
    addresses = refuse_private_driver_url(config, "playwright", url, allow_ws=True)
    if not _is_remote(config) or urlsplit(url.strip()).scheme.lower() not in _ALLOWED_API_SCHEMES:
        return url
    parts = urlsplit(url.strip())
    version_url = urlunsplit(parts._replace(path=f"{parts.path.rstrip('/')}/json/version/"))
    try:
        with open_api_session(_REMOTE_CONFIG, addresses, requests.cookies.RequestsCookieJar()) as session:
            resp = session.get(version_url, headers=headers or {}, timeout=timeout_s, allow_redirects=False)
        data = resp.json() if resp.status_code == 200 else None
        ws_url = data.get("webSocketDebuggerUrl") if isinstance(data, dict) else None
    except (requests.RequestException, ValueError):
        ws_url = None
    if not isinstance(ws_url, str) or not ws_url.strip():
        raise OpticsError(Code.E0102, "Playwright could not discover the remote browser endpoint; check the server logs for details.")
    ws_url = ws_url.strip()
    _refuse_private_url(ws_url, schemes=_WS_ONLY_SCHEMES, env_var=ENV_DRIVER_ALLOWED_HOSTS, label="playwright endpoint")
    return ws_url


_SOCKS5_OK = b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00"
_SOCKS5_DENIED = b"\x05\x02\x00\x01\x00\x00\x00\x00\x00\x00"
_SOCKS5_UNREACHABLE = b"\x05\x04\x00\x01\x00\x00\x00\x00\x00\x00"
_SOCKS5_UNSUPPORTED = b"\x05\x07\x00\x01\x00\x00\x00\x00\x00\x00"


async def _read_socks5_target(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> tuple[str, int] | None:
    """Complete a no-auth SOCKS5 CONNECT handshake and return ``(host, port)`` or ``None``."""
    ver, nmethods = await reader.readexactly(2)
    if ver != 5:
        return None
    methods = await reader.readexactly(nmethods)
    if 0 not in methods:
        writer.write(b"\x05\xff")
        await writer.drain()
        return None
    writer.write(b"\x05\x00")
    await writer.drain()
    ver, cmd, _, atyp = await reader.readexactly(4)
    if ver != 5 or cmd != 1:
        writer.write(_SOCKS5_UNSUPPORTED)
        await writer.drain()
        return None
    if atyp == 1:
        host = socket.inet_ntoa(await reader.readexactly(4))
    elif atyp == 3:
        length = (await reader.readexactly(1))[0]
        host = (await reader.readexactly(length)).decode("ascii", errors="strict")
    elif atyp == 4:
        host = socket.inet_ntop(socket.AF_INET6, await reader.readexactly(16))
    else:
        writer.write(_SOCKS5_UNSUPPORTED)
        await writer.drain()
        return None
    port = struct.unpack("!H", await reader.readexactly(2))[0]
    return host, port


async def _pipe_stream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while chunk := await reader.read(65536):
            writer.write(chunk)
            await writer.drain()
    except (OSError, asyncio.CancelledError):
        # Peer closed, reset, or session teardown cancelled the tunnel; close the peer writer in finally.
        return
    finally:
        with suppress(OSError):
            writer.close()


async def _open_verified_connection(
    host: str, port: int, addresses: tuple[str, ...]
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Dial a pre-verified IP when pinning is active, or ``host`` when explicitly allowlisted."""
    targets = addresses or (host,)
    per_target_s = min(3.0, 10.0 / len(targets))
    last_err: Exception | None = None
    for target in targets:
        try:
            return await asyncio.wait_for(asyncio.open_connection(target, port), timeout=per_target_s)
        except OSError as exc:
            last_err = exc
    raise OSError(f"Could not connect to {host}:{port}") from last_err


class BrowserNetworkGuard:
    """Loopback SOCKS5 proxy that enforces ``ENV_BROWSER_ALLOWED_HOSTS`` and IP pinning on every browser TCP connection."""

    def __init__(self) -> None:
        self._server: asyncio.AbstractServer | None = None
        self._tasks: set[asyncio.Task[Any]] = set()
        self.port: int = 0
        self.server_url: str = ""
        self.last_blocked: str | None = None

    async def start(self) -> str:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        self.server_url = f"socks5://127.0.0.1:{self.port}"
        return self.server_url

    async def stop(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.close()
        # Cancel active tunnels before server.wait_closed(), which waits for accepted sockets on Python 3.12+.
        tasks = tuple(self._tasks)
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if server is not None:
            with suppress(Exception):
                await server.wait_closed()

    def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.create_task(self._handle(reader, writer))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        up_writer: asyncio.StreamWriter | None = None
        try:
            target = await _read_socks5_target(reader, writer)
            if target is None:
                return
            host, port = target
            try:
                addresses = await asyncio.to_thread(
                    _refuse_private_host, host, port, env_var=ENV_BROWSER_ALLOWED_HOSTS, label="browser navigation"
                )
            except OpticsError as exc:
                self.last_blocked = exc.message
                writer.write(_SOCKS5_DENIED)
                await writer.drain()
                return
            try:
                up_reader, up_writer = await _open_verified_connection(host, port, addresses)
            except OSError:
                writer.write(_SOCKS5_UNREACHABLE)
                await writer.drain()
                return
            writer.write(_SOCKS5_OK)
            await writer.drain()
            await asyncio.gather(_pipe_stream(reader, up_writer), _pipe_stream(up_reader, writer))
        except (OSError, asyncio.IncompleteReadError, UnicodeDecodeError, asyncio.CancelledError):
            # Malformed handshake, aborted browser connection, or teardown cancellation; sockets close in finally.
            return
        finally:
            for stream in (up_writer, writer):
                if stream is not None:
                    with suppress(OSError):
                        stream.close()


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


_Pattern = tuple[str, int | None]
"""One OPTICS_TN3270_ALLOWED_HOSTS entry: a host, wildcard or network, and the port it allows (None for any)."""


def _split_pattern(pattern: str) -> _Pattern:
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
    host = host.rstrip(".")
    try:
        return ipaddress.ip_address(host) in ipaddress.ip_network(pat_host, strict=False)
    except ValueError:
        return fnmatch.fnmatchcase(host.casefold(), pat_host.casefold())


def _pattern_matches_target(host: str, port: int, pattern: _Pattern) -> bool:
    pat_host, pat_port = pattern
    if not pat_host or (pat_port is not None and pat_port != port):
        return False
    return _host_matches_pattern(host, pat_host)


def _ip_explicitly_allowed(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, port: int, patterns: list[_Pattern]) -> bool:
    for pat_host, pat_port in patterns:
        if pat_port is not None and pat_port != port:
            continue
        if _is_ip_pattern(pat_host) and ip in ipaddress.ip_network(pat_host, strict=False):
            return True
        if ip.is_loopback and pat_host.casefold() == "localhost":
            return True
    return False


def _validate_resolved_ip(
    raw_addr: str, host: str, port: int, patterns: list[_Pattern], ip_only_allowlist: bool
) -> None:
    original = ipaddress.ip_address(raw_addr.split("%", 1)[0])
    ip = _ipv4_inside(original)
    # An operator may write the same address in either form (::ffff:192.0.2.10 or 192.0.2.10), so both are matched.
    forms = (ip,) if ip == original else (ip, original)
    is_restricted = ip.is_link_local or ip.is_loopback or ip.is_unspecified
    if ip.is_multicast or (is_restricted and not any(_ip_explicitly_allowed(form, port, patterns) for form in forms)):
        raise OpticsError(
            Code.E0501, f"tn3270: resolved address '{raw_addr}' for '{host}' is blocked for remote callers.", hint=_ALLOWED_HOSTS_HINT
        )
    if ip_only_allowlist and not any(_pattern_matches_target(str(form), port, p) for form in forms for p in patterns):
        raise OpticsError(
            Code.E0501, f"tn3270: resolved address '{raw_addr}' is not allowed by {ENV_TN3270_ALLOWED_HOSTS}.", hint=_ALLOWED_HOSTS_HINT
        )


def _resolve_and_pin_ip(host: str, port: int, patterns: list[_Pattern]) -> str:
    try:
        infos = socket.getaddrinfo(host, port, socket.AF_UNSPEC, socket.SOCK_STREAM)
    except OSError as exc:
        raise OpticsError(Code.E0102, f"tn3270: failed to resolve host '{host}'.", cause=exc) from exc
    addrs = [info[4][0] for info in infos if info[4]]
    if not addrs:
        raise OpticsError(Code.E0102, f"tn3270: host '{host}' resolved to no addresses.")
    ip_only_allowlist = all(_is_ip_pattern(pat_host) for pat_host, _ in patterns)
    for raw_addr in addrs:
        _validate_resolved_ip(raw_addr, host, port, patterns, ip_only_allowlist)
    return addrs[0]


def _parse_tn3270_port(port: Any) -> int:
    if isinstance(port, int) and not isinstance(port, bool):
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
    # Every entry is parsed before any is matched, so a malformed one fails the start instead of hiding behind a match.
    patterns = [_split_pattern(tok) for tok in raw_allowed.split(",") if tok.strip()]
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
