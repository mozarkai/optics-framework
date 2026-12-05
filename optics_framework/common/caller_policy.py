"""What a remote caller (``Config.remote_caller``: ``optics serve``, HTTP MCP) may make the server touch."""
from collections.abc import Iterator
import fnmatch
import ipaddress
import os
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


def _pattern_matches_host(host: str, pattern: str) -> bool:
    pat = pattern.strip()
    if not pat:
        return False
    if pat.startswith("[") and "]" in pat:
        pat = pat[1 : pat.index("]")]
    elif pat.count(":") == 1 and pat.rsplit(":", 1)[1].isdigit():
        pat = pat.rsplit(":", 1)[0]
    try:
        return ipaddress.ip_address(host) in ipaddress.ip_network(pat, strict=False)
    except ValueError:
        return fnmatch.fnmatchcase(host.casefold(), pat.casefold())


def _tn3270_target(url: str | None, capabilities: dict[str, Any]) -> tuple[str, bool]:
    use_tls = bool(capabilities.get("use_tls", False))
    host = str(capabilities.get("host") or "").strip()
    if url:
        parts = urlsplit(url.strip())
        scheme = parts.scheme.lower()
        if scheme not in ("tn3270", "tn3270s"):
            raise OpticsError(Code.E0501, f"tn3270 URL must use tn3270:// or tn3270s://, got '{url}'.")
        host = parts.hostname or host
        use_tls = scheme == "tn3270s" or use_tls
    if not host:
        raise OpticsError(Code.E0501, "tn3270: remote session requires a target host")
    return host, use_tls


def refuse_tn3270_remote_target(url: str | None, capabilities: dict[str, Any]) -> None:
    """Enforce TN3270 host allowlist and optional verified-TLS requirement for remote callers."""
    raw_allowed = os.environ.get(ENV_TN3270_ALLOWED_HOSTS, "")
    patterns = [tok.strip() for tok in raw_allowed.split(",") if tok.strip()]
    if not patterns:
        raise OpticsError(Code.E0501, f"tn3270: remote sessions require {ENV_TN3270_ALLOWED_HOSTS} to allow target hosts")
    host, use_tls = _tn3270_target(url, capabilities)
    require_tls = os.environ.get(ENV_TN3270_REQUIRE_TLS, "").strip().lower() in ("1", "true", "yes", "on")
    if require_tls and (not use_tls or capabilities.get("verify_tls", True) is False):
        raise OpticsError(Code.E0501, f"tn3270: remote sessions require verified TLS ({ENV_TN3270_REQUIRE_TLS})")
    if not any(_pattern_matches_host(host, pat) for pat in patterns):
        raise OpticsError(Code.E0501, f"tn3270: host '{host}' is not allowed by {ENV_TN3270_ALLOWED_HOSTS}")
