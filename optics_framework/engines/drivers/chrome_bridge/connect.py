"""Capabilities, origin allowlist validation, and profile connection/bootstrap orchestration for the ``chrome`` driver."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal
from urllib.parse import SplitResult, urlsplit

import idna
from pydantic import BaseModel, ConfigDict, Field, field_validator

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger
from optics_framework.engines.drivers.chrome_bridge.browsers import (
    DetectedBrowser,
    DiskProfile,
    browser_named,
    detect_installed_browsers,
    find_browser,
    is_browser_running,
    launch_browser,
)
from optics_framework.engines.drivers.chrome_bridge.client import (
    BridgeClient,
    BridgeError,
    BridgeNotConnectedError,
    BridgeTimeoutError,
)
from optics_framework.engines.drivers.chrome_bridge.install import (
    conn_matches_browser,
    describe,
    ensure_bootstrapped,
    guide_extension_load,
    is_interactive,
    matches_selector,
    wait_for_connection,
)
from optics_framework.engines.drivers.chrome_bridge.protocol import extension_id, installed_extension_dir

SETUP_STEP = "Run `optics chrome setup`"

CONNECT_REFUSALS = {
    "version_skew": "The Optics extension in the browser is another version than Optics; reload the Optics extension.",
    "unauthorized": "The Optics Chrome Bridge broker refused this client.",
    "duplicate_instance": "Another connection claims the browser profile this run drives.",
    "ambiguous_target": "More than one connected browser profile matches.",
    "control_disabled": "Optics control is paused in the extension popup for this profile; turn on 'Allow Optics to control this profile'.",
}
CONNECT_CODES = {"ambiguous_target": Code.E0501}


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _port_suffix(parts: Any, scheme: str) -> str | None:
    try:
        port = parts.port
    except ValueError:
        return None
    return f":{port}" if port is not None and port != _DEFAULT_PORTS[scheme] else ""


def _origin_host(parts: SplitResult) -> str:
    """The host as a browser writes it in an origin: an internationalized name in punycode (UTS #46, as in URLs).
    UTS #46 maps the host as written: ``hostname`` is lowercased by ``str.lower``, which turns a final Σ into ς."""
    host = parts.hostname or ""
    if host.isascii():
        return host
    written = parts.netloc.rpartition("@")[2].partition(":")[0]
    try:
        return idna.encode(written, uts46=True, transitional=False).decode("ascii")
    except idna.IDNAError:
        return host


def origin_of(url: str) -> str | None:
    """Normalized ``scheme://host[:port]`` origin for an ``http`` or ``https`` URL, else ``None``."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    host = _origin_host(parts)
    if scheme not in _DEFAULT_PORTS or not host:
        return None
    suffix = _port_suffix(parts, scheme)
    if suffix is None:
        return None
    bracketed = f"[{host}]" if ":" in host else host
    return f"{scheme}://{bracketed}{suffix}"


def _normalize_allowed_origin(raw: str) -> str:
    parts = urlsplit(raw.strip())
    origin = origin_of(raw)
    if origin is None or parts.path not in ("", "/") or parts.query or parts.fragment or parts.username or parts.password:
        raise ValueError(f"invalid origin {raw!r}; use scheme://host[:port] (http or https only)")
    return origin


class ChromeCapabilities(BaseModel):
    """Validated capabilities for the ``chrome`` real-browser bridge driver."""

    model_config = ConfigDict(extra="forbid")

    profile: str | None = None
    browser: str | None = None
    tab: Literal["auto", "new", "active"] = "auto"
    auto_launch: bool = True
    auto_setup: bool = True
    trusted_input: bool = False
    # Wait For Response reads the run's tab through a debugger session kept open on it, so it is off unless asked for.
    capture_responses: bool = False
    allowed_origins: list[str] | None = None
    element_timeout_ms: int = Field(10000, ge=250, le=300000)
    navigation_timeout_ms: int = Field(60000, ge=500, le=300000)
    action_timeout_ms: int = Field(15000, ge=500, le=300000)
    connect_timeout_ms: int = Field(20000, ge=500, le=300000)
    settle_timeout_ms: int = Field(3000, ge=0, le=60000)
    background: bool = False

    @field_validator("allowed_origins")
    @classmethod
    def _validate_allowed_origins(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if not value:
            raise ValueError("allowed_origins cannot be empty; omit it to allow any origin")
        return list(dict.fromkeys(_normalize_allowed_origin(item) for item in value))


def check_origin_allowed(url: str, allowed_origins: list[str] | None) -> None:
    """Refuse a URL whose origin is outside ``allowed_origins`` before navigating."""
    if not allowed_origins:
        return
    origin = origin_of(url)
    if origin is not None and origin in allowed_origins:
        return
    allowed = ", ".join(allowed_origins)
    raise OpticsError(
        Code.E0401,
        message=f"Origin {origin or url!r} is outside capabilities.allowed_origins ({allowed}).",
    )


def wire_code(exc: BridgeError) -> str:
    """Normalized wire error code for a bridge exception."""
    if isinstance(exc, BridgeTimeoutError):
        return "timeout"
    if isinstance(exc, BridgeNotConnectedError):
        return "not_connected"
    return exc.code


def connect_error(exc: BaseException) -> OpticsError:
    """The Optics error for a failure while connecting (contract C1, connect column)."""
    code = wire_code(exc) if isinstance(exc, BridgeError) else ""
    text = CONNECT_REFUSALS.get(code, "Could not reach the Optics Chrome Bridge broker.")
    return OpticsError(CONNECT_CODES.get(code, Code.E0102), message=text.rstrip("."), hint=f"{SETUP_STEP}.", cause=exc)


def _listed(conns: list[dict[str, Any]]) -> str:
    return ", ".join(f"{describe(c)} (selector {str(c.get('instanceId') or '')[:8]!r})" for c in conns)


def _wanted(caps: ChromeCapabilities, detected: list[DetectedBrowser]) -> Callable[[dict[str, Any]], bool]:
    browser, profile = caps.browser, caps.profile

    def wanted(conn: dict[str, Any]) -> bool:
        return conn_matches_browser(conn, browser) and (not profile or matches_selector(conn, profile, detected))

    return wanted


def _pick(caps: ChromeCapabilities, live: list[dict[str, Any]]) -> dict[str, Any]:
    if caps.profile and len(live) > 1:
        raise OpticsError(
            Code.E0501,
            message=f"capabilities.profile {caps.profile!r} matches {len(live)} connected profiles: {_listed(live)}.",
            hint="Set capabilities.browser too, or use a selector that names one profile.",
        )
    return next((c for c in live if c.get("isDefault")), live[0])


def _disk_profiles(caps: ChromeCapabilities, detected: list[DetectedBrowser]) -> list[tuple[DetectedBrowser, DiskProfile]]:
    browser, profile = caps.browser, caps.profile
    return [
        (b, p) for b in detected if browser_named(b.key, b.display_name, browser)
        for p in b.profiles if not profile or p.matches(profile)
    ]


def _refuse_unknown_profile(caps: ChromeCapabilities, conns: list[dict[str, Any]], detected: list[DetectedBrowser]) -> None:
    selector = caps.profile
    if not selector or any(matches_selector(c, selector, detected) for c in conns):
        return
    if any(p.matches(selector) for b in detected for p in b.profiles):
        return
    on_disk = ", ".join(f"{p.name} ({b.display_name})" for b in detected for p in b.profiles)
    raise OpticsError(
        Code.E0501,
        message=f"No browser profile matches capabilities.profile {selector!r}. Connected: {_listed(conns) or 'none'}. "
                f"On disk: {on_disk or 'none'}.",
        hint="Use a selector from `optics chrome status`.",
    )


def _auto_launch(
    caps: ChromeCapabilities,
    detected: list[DetectedBrowser],
    wanted: Callable[[dict[str, Any]], bool],
    seen: set[str],
) -> dict[str, Any] | None:
    ready = [(b, p) for b, p in _disk_profiles(caps, detected) if p.extension_installed and b.binary and not b.unsupported]
    if not (caps.auto_launch and ready):
        return None
    browser, profile = ready[0]
    internal_logger.info("[Chrome] Opening %s (%s) to connect the Optics Chrome Bridge", browser.display_name, profile.name)
    launch_browser(str(browser.binary), profile_directory=profile.directory, restore_session=not is_browser_running(browser))
    return wait_for_connection(wanted, exclude_instance_ids=seen, timeout_s=caps.connect_timeout_ms / 1000.0)


def _guide(
    caps: ChromeCapabilities,
    detected: list[DetectedBrowser],
    wanted: Callable[[dict[str, Any]], bool],
    seen: set[str],
) -> dict[str, Any] | None:
    if not (caps.auto_setup and is_interactive()):
        return None
    browser, directory = find_browser(detected, caps.browser), None
    named = [(b, p) for b, p in _disk_profiles(caps, detected) if b.binary and not b.unsupported] if caps.profile else []
    if named:
        browser, profile = next((pair for pair in named if pair[0] is browser), named[0])
        directory = profile.directory
    return guide_extension_load(
        browser,
        predicate=wanted,
        exclude_instance_ids=seen,
        timeout_s=caps.connect_timeout_ms / 1000.0,
        printer=internal_logger.warning,
        open_browser=True,
        profile_directory=directory,
    )


def _not_connected(caps: ChromeCapabilities, conns: list[dict[str, Any]]) -> OpticsError:
    browser = caps.browser or "any Chromium browser"
    wanted = f"profile {caps.profile!r} of {browser}" if caps.profile else browser
    connected = f" Connected now: {_listed(conns)}." if conns else ""
    return OpticsError(
        Code.E0102,
        message=f"The Optics Chrome Bridge extension is not connected in {wanted}.{connected} {SETUP_STEP}, or load "
                f"the unpacked extension from {installed_extension_dir()} (ID {extension_id()}).",
        hint="A connected profile with no signed-in account is known only by its label in the extension popup or its "
             "selector from `optics chrome status`." if caps.profile and conns else None,
    )


def _open(
    caps: ChromeCapabilities,
    detected: list[DetectedBrowser],
    wanted: Callable[[dict[str, Any]], bool],
    seen: set[str],
) -> dict[str, Any] | None:
    """Open the profile that ``caps`` names, by launch or by guided setup; a selector that names two is refused, not opened by place on disk."""
    named = [(b, p) for b, p in _disk_profiles(caps, detected) if b.binary and not b.unsupported] if caps.profile else []
    if len(named) > 1:
        names = ", ".join(f"{p.directory} ({b.display_name})" for b, p in named)
        raise OpticsError(
            Code.E0501,
            message=f"capabilities.profile {caps.profile!r} names {len(named)} profiles that are not open: {names}.",
            hint="Set capabilities.browser too, or use the profile's folder name.",
        )
    return _auto_launch(caps, detected, wanted, seen) or _guide(caps, detected, wanted, seen)


def _bootstrap(caps: ChromeCapabilities, detected: list[DetectedBrowser]) -> None:
    if caps.auto_setup and (is_interactive() or any(b.extension_installed for b in detected)):
        ensure_bootstrapped(browsers=detected)


def connect_browser(client: BridgeClient, caps: ChromeCapabilities, *, launch: bool = True) -> dict[str, Any]:
    """Find the browser profile named by ``caps``; with ``launch``, set up, open or guide one that is not connected."""
    detected = detect_installed_browsers()
    if launch:
        _bootstrap(caps, detected)
    conns = client.connections(timeout_s=3.0)
    wanted = _wanted(caps, detected)
    live = [c for c in conns if wanted(c)]
    if live:
        conn = _pick(caps, live)
    else:
        _refuse_unknown_profile(caps, conns, detected)
        seen = {str(c.get("instanceId") or "") for c in conns}
        conn = _open(caps, detected, wanted, seen) if launch else None
        if conn is None:
            raise _not_connected(caps, conns)
        conn = {**conn, "opened": True}
    return conn


def refuse_paused(conn: dict[str, Any]) -> None:
    if conn.get("controlEnabled") is False:
        raise OpticsError(Code.E0102, message=CONNECT_REFUSALS["control_disabled"])
