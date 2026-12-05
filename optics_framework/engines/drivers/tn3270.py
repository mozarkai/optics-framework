"""IBM z/OS TN3270E terminal driver implementing Optics ``DriverInterface``."""

from __future__ import annotations

import codecs
import os
import re
from typing import Any, Callable, Dict, Optional
from urllib.parse import urlsplit
import weakref

import cv2
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from optics_framework.common import caller_policy, utils
from optics_framework.common.config_handler import expand_env
from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.logging_config import internal_logger, register_marked_secret
from optics_framework.common.models import invalid_fields
from optics_framework.engines.drivers.tn3270_model import CELL_H, CELL_W, Field3270, PFKey, Screen3270
from optics_framework.engines.drivers.tn3270_popup import Tn3270PopupScreen
from optics_framework.engines.drivers.tn3270_transport import (
    AID_KEYS,
    ConnectionSpec,
    Tn3270SessionLost,
    TnzTransport,
    Transport,
    resolve_model_geometry,
)

_TOKEN_KEY_RE = re.compile(r"^<([^>]+)>$")
_NUMERIC_CHARS = frozenset("0123456789+-., ")
_SPECIAL_ALIASES: dict[str, str] = {
    "PAGEUP": "PF7",
    "PAGEDOWN": "PF8",
    "ESCAPE": "CLEAR",
    "ESC": "CLEAR",
}


class Tn3270Capabilities(BaseModel):
    """Validated capabilities for the ``tn3270`` driver."""

    model_config = ConfigDict(extra="forbid")

    host: Optional[str] = None
    port: Optional[int] = Field(None, ge=1, le=65535)
    use_tn3270e: bool = True
    lu_name: Optional[str] = None
    model: str = "IBM-3278-2-E"
    codepage: str = "cp037"
    use_tls: bool = False
    verify_tls: bool = True
    ca_cert: Optional[str] = None
    client_cert: Optional[str] = None
    client_key: Optional[str] = None
    client_key_password: Optional[str] = None
    connect_timeout_ms: int = Field(30000, ge=500, le=300000)
    aid_timeout_ms: int = Field(15000, ge=500, le=300000)
    settle_quiet_ms: int = Field(150, ge=0, le=10000)
    settle_timeout_ms: int = Field(3000, ge=0, le=60000)
    back_key: str = "PF3"
    scroll_keys: Dict[str, str] = Field(
        default_factory=lambda: {"up": "PF7", "down": "PF8", "left": "PF10", "right": "PF11"}
    )
    strict_overflow: bool = True

    @field_validator("codepage")
    @classmethod
    def _validate_codepage(cls, value: str) -> str:
        try:
            import ebcdic as _ebcdic  # noqa: F401 - register extended IBM codepages
        except ImportError:
            internal_logger.debug("Optional 'ebcdic' package unavailable while validating codepage %s.", value)
        try:
            codecs.lookup(value)
        except LookupError as exc:
            raise ValueError(f"unknown EBCDIC codepage '{value}'") from exc
        cleaned = value.strip()
        if not cleaned or not cleaned[-1].isdigit():
            raise ValueError(f"codepage '{value}' must end in a numeric codepage id (e.g. cp037, cp1047)")
        return cleaned

    @model_validator(mode="after")
    def _validate_scroll_keys(self) -> "Tn3270Capabilities":
        unknown = set(self.scroll_keys) - {"up", "down", "left", "right"}
        if unknown:
            raise ValueError(f"unsupported scroll_keys direction(s): {', '.join(sorted(unknown))}")
        return self


def resolve_tn3270_cert_path(raw_path: Optional[str], project_path: Optional[str]) -> Optional[str]:
    """Resolve a relative TLS certificate/key path against ``project_path`` when configured."""
    if not raw_path:
        return None
    expanded = os.path.expanduser(raw_path)
    if project_path and not os.path.isabs(expanded):
        return os.path.abspath(os.path.join(project_path, expanded))
    return expanded


def _split_url_endpoint(url: str, caps: Tn3270Capabilities) -> tuple[Optional[str], Optional[int], bool]:
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    if scheme not in ("tn3270", "tn3270s"):
        raise OpticsError(Code.E0501, message=f"tn3270 URL must use tn3270:// or tn3270s://, got '{url}'.")
    try:
        url_port = parts.port
    except ValueError as exc:
        raise OpticsError(Code.E0501, message=f"tn3270 URL has an invalid port: '{url}'.", cause=exc) from exc
    return parts.hostname or caps.host, url_port or caps.port, (scheme == "tn3270s" or caps.use_tls)


def _parse_endpoint(url: Optional[str], caps: Tn3270Capabilities) -> tuple[str, int, bool]:
    if url:
        host, port, use_tls = _split_url_endpoint(url, caps)
    else:
        host, port, use_tls = caps.host, caps.port, caps.use_tls
    if not host:
        raise OpticsError(Code.E0501, message="tn3270 requires either url (tn3270://host:port) or capabilities.host.")
    default_port = 992 if use_tls else 23
    return host, port or default_port, use_tls


def _normalize_key(raw: str | utils.SpecialKey) -> str:
    text = raw.value if isinstance(raw, utils.SpecialKey) else utils.strip_sensitive_prefix(str(raw))
    token = text.strip()
    if match := _TOKEN_KEY_RE.match(token):
        token = match.group(1).strip()
    upper = token.upper().replace("-", "").replace("_", "")
    if upper.startswith(("KEY", "AID")) and len(upper) > 3:
        upper = upper[3:]
    return _SPECIAL_ALIASES.get(upper, upper)


class Tn3270(DriverInterface):
    """TN3270E terminal driver backed by pure-Python ``IBM/tnz``."""

    DEPENDENCY_TYPE = "driver_sources"
    NAME = "tn3270"

    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        event_sdk: Optional[EventSDK] = None,
        transport_factory: Optional[Callable[[ConnectionSpec], Transport]] = None,
    ) -> None:
        if event_sdk is None:
            raise OpticsError(Code.E0101, message="The tn3270 driver needs an EventSDK.")
        self.event_sdk = event_sdk
        raw_cfg = config or {}
        self.url: Optional[str] = raw_cfg.get("url")
        raw_caps = raw_cfg.get("capabilities") or {}
        try:
            self.capabilities = Tn3270Capabilities(**raw_caps)
        except ValidationError as exc:
            raise OpticsError(
                Code.E0503,
                message=f"Invalid tn3270 capabilities: {invalid_fields(exc, raw_caps, 'capabilities')}",
            ) from None
        self._transport_factory = transport_factory or TnzTransport
        self._transport: Optional[Transport] = None
        self._transport_finalizer: Optional[weakref.finalize] = None
        self._endpoint_key: str = ""
        self._endpoint_label: str = ""
        self._generation = 0
        self._cached_gen = -1
        self._cached_screen: Optional[Screen3270] = None
        self._cached_xml: Optional[str] = None
        self._cached_png: Optional[bytes] = None

    @property
    def driver(self) -> Optional[Transport]:
        """Expose live transport for ``TestRunner._end_of_run_driver_open``."""
        return self._transport if (self._transport is not None and self._transport.is_connected()) else None

    def _require_transport(self) -> Transport:
        if self._transport is None:
            raise OpticsError(Code.E0101, message="TN3270 session is not active. Call launch_app first.")
        if not self._transport.is_connected():
            raise OpticsError(Code.E0106, message="TN3270 session disconnected.")
        return self._transport

    def _bump(self) -> None:
        self._generation += 1

    def snapshot(self, *, drain: bool = True) -> Screen3270:
        transport = self._require_transport()
        if drain:
            transport.drain(0.01)
            self._bump()
        if self._cached_screen is not None and self._cached_gen == self._generation:
            return self._cached_screen
        planes = transport.read_planes()
        screen = Screen3270.from_planes(
            planes.rows,
            planes.cols,
            planes.curadd,
            planes.locked,
            planes.plane_fa,
            planes.plane_dc,
            planes.plane_fg,
            planes.plane_bg,
            planes.plane_eh,
            encoding=self.capabilities.codepage,
            model=planes.model,
            lu_name=planes.lu_name,
        )
        self._cached_gen = self._generation
        self._cached_screen = screen
        self._cached_xml = None
        self._cached_png = None
        return screen

    def render_xml(self) -> str:
        screen = self.snapshot(drain=True)
        if self._cached_xml is None:
            self._cached_xml = screen.to_xml()
        return self._cached_xml

    def render_png(self) -> bytes:
        screen = self.snapshot(drain=True)
        if self._cached_png is None:
            frame = screen.render_bgr()
            ok, buf = cv2.imencode(".png", frame)
            if not ok:
                raise OpticsError(Code.E0303, message="Failed to encode rendered 3270 screen as PNG.")
            self._cached_png = bytes(buf)
        return self._cached_png

    def get_window_size(self) -> dict[str, int]:
        if self._transport is not None and self._transport.is_connected():
            screen = self.snapshot(drain=False)
            rows, cols = screen.rows, screen.cols
        else:
            rows, cols, _ = resolve_model_geometry(self.capabilities.model)
        return {"width": cols * CELL_W, "height": rows * CELL_H}

    def _is_connected_to(self, label: str) -> bool:
        return bool(self._transport and self._transport.is_connected() and self._endpoint_key == label)

    def _build_connection_spec(
        self,
        host: str,
        port: int,
        use_tls: bool,
        *,
        connect_host: Optional[str],
        project_path: Optional[str],
        key_password: Optional[str],
    ) -> ConnectionSpec:
        caps = self.capabilities
        return ConnectionSpec(
            host=host,
            port=port,
            connect_host=connect_host,
            use_tn3270e=caps.use_tn3270e,
            lu_name=caps.lu_name,
            model=caps.model,
            codepage=caps.codepage,
            use_tls=use_tls,
            verify_tls=caps.verify_tls,
            ca_cert=resolve_tn3270_cert_path(caps.ca_cert, project_path),
            client_cert=resolve_tn3270_cert_path(caps.client_cert, project_path),
            client_key=resolve_tn3270_cert_path(caps.client_key, project_path),
            client_key_password=key_password,
            connect_timeout_s=caps.connect_timeout_ms / 1000.0,
            aid_timeout_s=caps.aid_timeout_ms / 1000.0,
            settle_quiet_s=caps.settle_quiet_ms / 1000.0,
            settle_timeout_s=caps.settle_timeout_ms / 1000.0,
        )

    def _resolve_launch_target(
        self, app_identifier: str | None
    ) -> tuple[str, int, bool, Optional[str], Optional[str], Optional[str], Optional[str]]:
        config = self.event_sdk.config_handler.config
        remote = getattr(config, "remote_caller", False) is True
        target_url = app_identifier if (app_identifier and "://" in app_identifier) else self.url
        key_password = self.capabilities.client_key_password
        if not remote:
            target_url = expand_env(target_url) if target_url else target_url
            key_password = expand_env(key_password) if key_password else key_password
            if key_password:
                register_marked_secret(f"@:{key_password}")
        pinned_ip = (
            caller_policy.refuse_tn3270_remote_target(target_url, self.capabilities.model_dump(), resolve_dns=True)
            if remote
            else None
        )
        host, port, use_tls = _parse_endpoint(target_url, self.capabilities)
        return host, port, use_tls, pinned_ip, getattr(config, "project_path", None), key_password, target_url

    def launch_app(
        self,
        app_identifier: str | None = None,
        app_activity: str | None = None,  # noqa: ARG002 - DriverInterface contract
        event_name: str | None = None,
    ) -> Optional[str]:
        host, port, use_tls, pinned_ip, project_path, key_password, _ = self._resolve_launch_target(app_identifier)
        label = f"{'tn3270s' if use_tls else 'tn3270'}://{host}:{port}"
        if self._is_connected_to(label):
            return self._endpoint_label
        if self._transport is not None:
            self.terminate()
        spec = self._build_connection_spec(
            host, port, use_tls, connect_host=pinned_ip, project_path=project_path, key_password=key_password
        )
        transport = self._transport_factory(spec)
        try:
            transport.connect()
        except Exception:
            transport.close()
            raise
        self._transport = transport
        self._transport_finalizer = weakref.finalize(self, transport.close)
        self._endpoint_key = label
        self._endpoint_label = self.capabilities.lu_name or f"{host}:{port}"
        self._bump()
        if event_name:
            self.event_sdk.capture_event(event_name)
        return self._endpoint_label

    def terminate(self) -> None:
        transport = self._transport
        finalizer = self._transport_finalizer
        self._transport = None
        self._transport_finalizer = None
        self._cached_screen = None
        self._cached_xml = None
        self._cached_png = None
        if finalizer is not None:
            finalizer.detach()
        if transport is not None:
            transport.close()
        self.event_sdk.send_all_events()

    def press_coordinates(self, coor_x: int, coor_y: int, event_name: Optional[str] = None) -> None:
        screen = self.snapshot(drain=False)
        col = max(1, min(screen.cols, int(coor_x) // CELL_W + 1))
        row = max(1, min(screen.rows, int(coor_y) // CELL_H + 1))
        self._require_transport().set_cursor(row, col)
        self._bump()
        if event_name:
            self.event_sdk.capture_event(event_name)

    def press_element(self, element: Any, repeat: int = 1, event_name: Optional[str] = None) -> None:
        if isinstance(element, PFKey):
            for _ in range(max(1, int(repeat))):
                self.press_keycode(element.key, event_name=event_name)
            return
        if not isinstance(element, Field3270):
            raise OpticsError(Code.E0403, message=f"Expected Field3270 handle, got {type(element).__name__}.")
        screen = self.snapshot(drain=False)
        target = screen.resolve_input_field(element) or element
        self._require_transport().set_cursor(target.row, target.col)
        self._bump()
        if event_name:
            self.event_sdk.capture_event(event_name)

    def enter_text(self, text: str | utils.SpecialKey, event_name: Optional[str] = None) -> None:
        if isinstance(text, utils.SpecialKey):
            self.press_keycode(text.value, event_name=event_name)
            return
        plain = utils.strip_sensitive_prefix(str(text))
        self._require_transport().write_text(plain)
        self._bump()
        if event_name:
            self.event_sdk.capture_event(event_name)

    def _resolve_writable_field(self, element: Any) -> Field3270:
        if isinstance(element, PFKey):
            raise OpticsError(Code.E0405, message=f"Cannot modify PF key '{element.key}'.")
        if not isinstance(element, Field3270):
            raise OpticsError(Code.E0403, message=f"Expected Field3270 handle, got {type(element).__name__}.")
        target = self.snapshot(drain=False).resolve_input_field(element)
        if target is None:
            raise OpticsError(Code.E0405, message=f"Field '{element.id}' is protected and has no paired input field.")
        return target

    def enter_text_element(self, element: Any, text: str | utils.SpecialKey, event_name: Optional[str] = None) -> None:
        target = self._resolve_writable_field(element)
        if isinstance(text, utils.SpecialKey):
            self._require_transport().set_cursor(target.row, target.col)
            self._bump()
            self.press_keycode(text.value, event_name=event_name)
            return
        plain = utils.strip_sensitive_prefix(str(text))
        if target.non_display:
            register_marked_secret(f"@:{plain}")
            internal_logger.info("Entering %d chars into non-display field %s", len(plain), target.id)
        if target.numeric and plain and not all(ch in _NUMERIC_CHARS for ch in plain):
            raise OpticsError(Code.E0403, message=f"Field '{target.id}' accepts numeric characters only.")
        if self.capabilities.strict_overflow and len(plain) > target.length:
            raise OpticsError(
                Code.E0403,
                message=f"Text length {len(plain)} exceeds field '{target.id}' capacity ({target.length}).",
            )
        self._require_transport().write_at(
            target.row,
            target.col,
            plain,
            erase=True,
            strict_overflow=self.capabilities.strict_overflow,
        )
        self._bump()
        if event_name:
            self.event_sdk.capture_event(event_name)

    def enter_text_using_keyboard(self, text_input: str | utils.SpecialKey, event_name: Optional[str] = None) -> None:
        if isinstance(text_input, utils.SpecialKey):
            self.press_keycode(text_input.value, event_name=event_name)
            return
        raw = str(text_input)
        if _TOKEN_KEY_RE.match(raw.strip()):
            self.press_keycode(raw, event_name=event_name)
            return
        self.enter_text(raw, event_name=event_name)

    def clear_text(self, event_name: Optional[str] = None) -> None:
        self._require_transport().erase_eof()
        self._bump()
        if event_name:
            self.event_sdk.capture_event(event_name)

    def clear_text_element(self, element: Any, event_name: Optional[str] = None) -> None:
        target = self._resolve_writable_field(element)
        self._require_transport().erase_at(target.row, target.col)
        self._bump()
        if event_name:
            self.event_sdk.capture_event(event_name)

    def get_text_element(self, element: Any) -> str:
        if isinstance(element, PFKey):
            return element.label
        if not isinstance(element, Field3270):
            raise OpticsError(Code.E0403, message=f"Expected Field3270 handle, got {type(element).__name__}.")
        if element.non_display:
            internal_logger.warning("Refusing to read text of non-display field %s.", element.id)
            return ""
        return element.text.strip()

    def press_keycode(self, keycode: str, event_name: Optional[str] = None) -> None:
        key = _normalize_key(keycode)
        if key == "BACK":
            self.go_back(event_name=event_name)
            return
        transport = self._require_transport()
        if key in AID_KEYS:
            transport.send_aid(key)
        else:
            transport.send_local_key(key)
        self._bump()
        if event_name:
            self.event_sdk.capture_event(event_name)

    def go_back(self, event_name: Optional[str] = None) -> None:
        self.press_keycode(self.capabilities.back_key, event_name=event_name)

    def scroll(self, direction: str, duration: int, event_name: Optional[str] = None) -> None:  # noqa: ARG002
        key = self.capabilities.scroll_keys.get(direction.strip().lower())
        if not key:
            raise OpticsError(Code.E0403, message=f"Unsupported scroll direction '{direction}' for tn3270.")
        self.press_keycode(key, event_name=event_name)

    def is_element_enabled(self, element: Any) -> bool:
        if isinstance(element, PFKey):
            return True
        if isinstance(element, Field3270):
            return not element.protected
        return super().is_element_enabled(element)

    def popup_screen(self, source: Optional[str]) -> Tn3270PopupScreen:
        return Tn3270PopupScreen(source)

    @staticmethod
    def is_dead_session_error(exc: BaseException) -> bool:
        return isinstance(exc, Tn3270SessionLost) or (isinstance(exc, OpticsError) and exc.code == Code.E0106)

    def launch_other_app(self, app_name: str, event_name: str | None = None) -> None:
        self._unsupported("launch_other_app")

    def get_app_version(self) -> str:
        self._unsupported("get_app_version")

    def press_percentage_coordinates(
        self, percentage_x: float, percentage_y: float, repeat: int, event_name: Optional[str] = None
    ) -> None:
        self._unsupported("press_percentage_coordinates")

    def swipe(self, x_coor: int, y_coor: int, direction: str, swipe_length: int, event_name: Optional[str] = None) -> None:
        self._unsupported("swipe")

    def swipe_percentage(self, *_args: Any, **_kwargs: Any) -> None:
        self._unsupported("swipe_percentage")

    def swipe_element(self, element: str, direction: str, swipe_length: int, event_name: Optional[str] = None) -> None:
        self._unsupported("swipe_element")

    def force_terminate_app(self, app_name: str, event_name: Optional[str] = None) -> None:
        self._unsupported("force_terminate_app")

    def get_driver_session_id(self) -> Optional[str]:
        self._unsupported("get_driver_session_id")

    def execute_script(self, script: str, *args: Any, event_name: Optional[str] = None) -> Any:
        self._unsupported("execute_script")

    def is_element_checked(self, element: Any) -> bool:
        self._unsupported("is_element_checked")
