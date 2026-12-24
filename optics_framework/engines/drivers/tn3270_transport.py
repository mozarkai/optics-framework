"""TN3270E wire transport abstraction and pure-Python ``IBM/tnz`` adapter."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import re
import ssl
import threading
import time
from typing import Any, Callable, Optional, Protocol

from optics_framework.common.error import Code, NotActed, OpticsError
from optics_framework.common.logging_config import internal_logger

_MODEL_SIZES: dict[str, tuple[int, int, str]] = {
    "2": (24, 80, "IBM-3278-2-E"),
    "3": (32, 80, "IBM-3278-3-E"),
    "4": (43, 80, "IBM-3278-4-E"),
    "5": (27, 132, "IBM-3278-5-E"),
}

_AID_METHODS: dict[str, str] = {
    "ENTER": "enter",
    "RETURN": "enter",
    "CLEAR": "clear",
    "CLR": "clear",
    "ATTN": "attn",
    **{f"PF{i}": f"pf{i}" for i in range(1, 25)},
    **{f"F{i}": f"pf{i}" for i in range(1, 25)},
    **{f"PA{i}": f"pa{i}" for i in range(1, 4)},
}
AID_KEYS = frozenset(_AID_METHODS)
_MODEL_SUFFIX_RE = re.compile(r"-([2-5])(?:-|$)")

_LOCAL_METHODS: dict[str, str] = {
    "TAB": "key_tab",
    "BACKTAB": "key_backtab",
    "HOME": "key_home",
    "END": "key_end",
    "NEWLINE": "key_newline",
    "NL": "key_newline",
    "ERASEEOF": "key_eraseeof",
    "EEOF": "key_eraseeof",
    "ERASEINPUT": "key_eraseinput",
    "EINP": "key_eraseinput",
    "BACKSPACE": "key_backspace",
    "BS": "key_backspace",
    "DELETE": "key_delete",
    "DEL": "key_delete",
    "UP": "key_curup",
    "DOWN": "key_curdown",
    "LEFT": "key_curleft",
    "RIGHT": "key_curright",
}


class Tn3270SessionLost(OpticsError):
    """Raised when the remote TN3270E TCP/TLS connection drops or rejects."""

    def __init__(self, message: str) -> None:
        super().__init__(Code.E0106, message=message)


@dataclass(frozen=True)
class ConnectionSpec:
    host: str
    port: int
    connect_host: Optional[str] = None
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
    connect_timeout_s: float = 30.0
    aid_timeout_s: float = 15.0
    settle_quiet_s: float = 0.15
    settle_timeout_s: float = 3.0


@dataclass(frozen=True)
class RawPlanes:
    rows: int
    cols: int
    curadd: int
    locked: bool
    plane_fa: bytes
    plane_dc: bytes
    plane_fg: bytes
    plane_bg: bytes
    plane_eh: bytes
    model: str
    lu_name: str
    plane_cs: bytes
    charsets: Mapping[int, str]


class Transport(Protocol):
    """Internal TN3270 transport port (``TnzTransport`` in prod, fakes in unit tests)."""

    def connect(self) -> None: ...
    def close(self) -> None: ...
    def is_connected(self) -> bool: ...
    def read_planes(self) -> RawPlanes: ...
    def set_cursor(self, row: int, col: int) -> None: ...
    def write_text(self, text: str, *, strict_overflow: bool = True) -> None: ...
    def erase_eof(self) -> None: ...
    def send_local_key(self, name: str) -> None: ...
    def send_aid(self, name: str) -> None: ...
    def write_at(self, row: int, col: int, text: str, *, erase: bool = True, strict_overflow: bool = True, field_data_addr: int | None = None) -> None: ...
    def erase_at(self, row: int, col: int, field_data_addr: int | None = None) -> None: ...
    def drain(self, timeout_s: float = 0.05) -> None: ...


def resolve_model_geometry(model: str) -> tuple[int, int, str]:
    """Map model string (``2``..``5``, ``IBM-3279-4-E``, or ``IBM-DYNAMIC``) to ``(rows, cols, terminal_type)``."""
    cleaned = model.strip().upper()
    if cleaned in _MODEL_SIZES:
        return _MODEL_SIZES[cleaned]
    if match := _MODEL_SUFFIX_RE.search(cleaned):
        rows, cols, _ = _MODEL_SIZES[match.group(1)]
        return rows, cols, cleaned
    return 24, 80, cleaned or "IBM-3278-2-E"


def _unverified_ssl_context(cafile: Optional[str]) -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=cafile)  # NOSONAR verify_tls=False is explicit opt-in for lab/self-signed TN3270S hosts
    ctx.check_hostname = False  # NOSONAR verify_tls=False is explicit opt-in for lab/self-signed TN3270S hosts
    ctx.verify_mode = ssl.CERT_NONE  # NOSONAR verify_tls=False is explicit opt-in for lab/self-signed TN3270S hosts
    return ctx


def _build_ssl_context(spec: ConnectionSpec) -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=spec.ca_cert) if spec.verify_tls else _unverified_ssl_context(spec.ca_cert)
    if spec.client_cert:
        ctx.load_cert_chain(
            certfile=spec.client_cert,
            keyfile=spec.client_key,
            password=spec.client_key_password,
        )
    return ctx


def _pin_loop_connection(loop: Any, connect_host: str, tls_hostname: str) -> Any:
    orig_create = loop.create_connection

    def _pinned_create(protocol_factory: Any, _host: Any, port: Any, **kwargs: Any) -> Any:
        if kwargs.get("ssl") is not None and "server_hostname" not in kwargs:
            kwargs["server_hostname"] = tls_hostname
        return orig_create(protocol_factory, connect_host, port, **kwargs)

    loop.create_connection = _pinned_create
    return orig_create


def _assert_writable_cursor(client: Any) -> tuple[int, int]:
    addr0 = client.curadd
    faddr, fattr = client.field(addr0)
    if faddr == addr0 or (fattr & 0x20):
        raise OpticsError(Code.E0405, message="Target 3270 position rejected input (protected field).")
    return addr0, faddr


NO_FIELD = -1
"""The field address of a cursor on a screen with no field attributes, as ``tnz``'s ``field()`` reports it."""


def _require_same_field(client: Any, expected_data_addr: int | None) -> None:
    """Refuse when the host replaced the screen while the step waited for the keyboard, so the field moved.

    ``expected_data_addr`` is the first data address of the field the step resolved before the wait (its field
    attribute sits one cell before, wrapping at the buffer end), or ``NO_FIELD`` when that screen had none.
    Nothing has been typed yet, so the step may locate the field again.
    """
    if expected_data_addr is None:
        return
    faddr, _ = client.field(client.curadd)
    expected = NO_FIELD if expected_data_addr == NO_FIELD else (expected_data_addr - 1) % client.buffer_size
    if faddr != expected:
        raise NotActed("The host changed the screen while the step waited; the field that was resolved is gone.")


def _field_capacity(client: Any, addr0: int, faddr: int) -> int:
    if faddr < 0:
        return client.maxcol - (addr0 % client.maxcol)
    next_fa, _ = client.next_field(addr0)
    if addr0 < next_fa:
        return next_fa - addr0
    return client.buffer_size + next_fa - addr0


def _erase_eof_in_worker(client: Any) -> None:
    addr0, faddr = _assert_writable_cursor(client)
    if faddr < 0:
        span = client.maxcol - (addr0 % client.maxcol)
        zeros = b"\x00" * span
        for plane in (client.plane_dc, client.plane_eh, client.plane_cs, client.plane_fg, client.plane_bg):
            client.ucba(plane, addr0, zeros)
        return
    if not client.key_eraseeof():
        raise OpticsError(Code.E0405, message="Target 3270 position rejected erase (protected field).")


def _require_text_fits(client: Any, text: str, *, strict_overflow: bool = True) -> None:
    """Refuse ``text`` that the field at the cursor cannot take; the field is not changed."""
    addr0, faddr = _assert_writable_cursor(client)
    if strict_overflow:
        cap = _field_capacity(client, addr0, faddr)
        if len(text) > cap:
            raise OpticsError(Code.E0403, message=f"Text length {len(text)} exceeds field capacity ({cap}).")
    try:
        text.encode(client.encoding)
    except UnicodeEncodeError as exc:
        raise OpticsError(
            Code.E0403,
            message="Input contains characters not encodable in terminal codepage.",
            cause=exc,
        ) from exc


def _key_data_in_worker(client: Any, text: str) -> None:
    """Type ``text`` at the cursor; on a screen with no field, tnz would set the MDT bit on the last cell."""
    _, faddr = _assert_writable_cursor(client)
    if faddr >= 0:
        client.key_data(text)
        return
    last = client.plane_fa[-1]
    try:
        client.key_data(text)
    finally:
        client.plane_fa[-1] = last


def _write_text_in_worker(client: Any, text: str, *, strict_overflow: bool = True) -> None:
    _require_text_fits(client, text, strict_overflow=strict_overflow)
    if text:
        _key_data_in_worker(client, text)


class TnzTransport:
    """Thread-isolated ``IBM/tnz`` TN3270E transport with private asyncio event loop."""

    def __init__(self, spec: ConnectionSpec) -> None:
        self.spec = spec
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="optics-tn3270")
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._tnz: Any = None
        self._connected = False
        self._closed = False
        # Set by close() from another thread, so a wait on the host ends within one 0.25 s slice.
        self._cancel = threading.Event()

    def _run(self, fn: Callable[[], Any]) -> Any:
        return self._executor.submit(fn).result()

    def _stop_if_closing(self) -> None:
        if self._cancel.is_set():
            self._connected = False
            raise Tn3270SessionLost("The TN3270 transport was closed while it waited on the host.")

    def _init_worker_loop(self) -> None:
        if self._loop is None:
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)

    def _create_tnz(self) -> Any:
        try:
            import ebcdic as _ebcdic  # noqa: F401 - registers cp1047 and IBM codepages
        except ImportError:
            internal_logger.debug("Optional 'ebcdic' package not installed; using stdlib codecs only.")
        try:
            from tnz.tnz import Tnz
        except ImportError as exc:
            raise OpticsError(
                Code.E0501,
                message="The 'tnz' package is not installed; install it with 'optics setup --install tn3270'.",
                cause=exc,
            ) from exc

        spec = self.spec

        class _OpticsTnz(Tnz):
            def _Tnz__create_context(self, _verifycert: Any = None) -> ssl.SSLContext:
                return _build_ssl_context(spec)

        rows, cols, term_type = resolve_model_geometry(spec.model)
        client = _OpticsTnz()
        client.use_tn3270e = spec.use_tn3270e
        client.lu_name = spec.lu_name or None
        client.terminal_type = term_type
        client.capable_color = True
        client.dmaxrow, client.dmaxcol = 24, 80
        if "DYNAMIC" not in term_type:
            client.amaxrow, client.amaxcol = rows, cols
            client.maxrow, client.maxcol = rows, cols
            client.buffer_size = rows * cols
            for attr in ("plane_dc", "plane_fa", "plane_eh", "plane_cs", "plane_fg", "plane_bg"):
                setattr(client, attr, bytearray(client.buffer_size))
        client.encoding = spec.codepage
        return client

    def connect(self) -> None:
        def _do() -> None:
            self._stop_if_closing()
            self._init_worker_loop()
            client = self._create_tnz()
            orig_create = (
                _pin_loop_connection(self._loop, self.spec.connect_host, self.spec.host)
                if self.spec.connect_host
                else None
            )
            try:
                client.connect(
                    host=self.spec.connect_host or self.spec.host,
                    port=self.spec.port,
                    secure=self.spec.use_tls,
                    verifycert=self.spec.verify_tls,
                )
                self._tnz = client
                self._connected = True
                self._wait_initial_banner(client)
            except OSError as exc:
                self.close_in_worker()
                raise OpticsError(
                    Code.E0102,
                    message=f"Failed to connect TN3270E to {self.spec.host}:{self.spec.port}.",
                    cause=exc,
                ) from exc
            finally:
                if orig_create is not None and self._loop is not None:
                    self._loop.create_connection = orig_create

        self._run(_do)

    def _has_screen_content(self, client: Any) -> bool:
        return (
            not client.pwait
            and not client.system_lock_wait
            and (any(client.plane_fa) or any(client.plane_dc))
        )

    def _wait_initial_banner(self, client: Any) -> None:
        deadline = time.monotonic() + self.spec.connect_timeout_s
        while time.monotonic() < deadline:
            self._stop_if_closing()
            if client.seslost:
                cause = client.seslost[1] if isinstance(client.seslost, tuple) and len(client.seslost) > 1 else None
                self.close_in_worker()
                raise OpticsError(
                    Code.E0102,
                    message=f"Could not connect TN3270E session to {self.spec.host}:{self.spec.port}.",
                    cause=cause,
                ) from (cause if isinstance(cause, BaseException) else None)
            if self._has_screen_content(client):
                self._settle_in_worker(client)
                return
            client.wait(timeout=max(0.02, min(0.25, deadline - time.monotonic())))
        self.close_in_worker()
        raise OpticsError(
            Code.E0102,
            message=f"Timed out waiting for initial 3270 screen from {self.spec.host}:{self.spec.port}.",
        )

    def close_in_worker(self) -> None:
        client = self._tnz
        self._tnz = None
        self._connected = False
        if client is not None:
            try:
                client.shutdown()
            except (Exception, asyncio.CancelledError) as exc:  # tnz cancels its own tasks on shutdown
                internal_logger.debug("TN3270 shutdown error ignored: %s", exc)
        if self._loop is not None:
            try:
                if not self._loop.is_closed():
                    self._loop.run_until_complete(asyncio.sleep(0))
                    self._loop.close()
            except (Exception, asyncio.CancelledError) as exc:
                internal_logger.debug("TN3270 loop close error ignored: %s", exc)
            finally:
                self._loop = None

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        # Wake a connect that waits on the host; its shutdown is queued behind it and runs next.
        self._cancel.set()
        try:
            self._run(self.close_in_worker)
        except RuntimeError:
            internal_logger.debug("TN3270 executor already shut down during close.")
        finally:
            self._executor.shutdown(wait=True)

    def is_connected(self) -> bool:
        return self._connected and self._tnz is not None and not self._tnz.seslost

    def _require_client(self) -> Any:
        if self._tnz is None or not self._connected:
            raise OpticsError(Code.E0101, message="TN3270 session is not connected. Call launch_app first.")
        if self._tnz.seslost:
            self._connected = False
            raise Tn3270SessionLost("TN3270 host disconnected.")
        return self._tnz

    def read_planes(self) -> RawPlanes:
        def _do() -> RawPlanes:
            client = self._require_client()
            return RawPlanes(
                rows=client.maxrow,
                cols=client.maxcol,
                curadd=client.curadd,
                locked=bool(client.pwait or client.system_lock_wait),
                plane_fa=bytes(client.plane_fa),
                plane_dc=bytes(client.plane_dc),
                plane_fg=bytes(client.plane_fg),
                plane_bg=bytes(client.plane_bg),
                plane_eh=bytes(client.plane_eh),
                model=client.terminal_type,
                lu_name=client.lu_name or "",
                plane_cs=bytes(client.plane_cs),
                charsets={charset: info.name for charset, info in client.codec_info.items()},
            )

        return self._run(_do)

    def drain(self, timeout_s: float = 0.05) -> None:
        def _do() -> None:
            client = self._require_client()
            client.wait(timeout=timeout_s)
            if client.seslost:
                self._connected = False
                raise Tn3270SessionLost("TN3270 host disconnected.")

        self._run(_do)

    def set_cursor(self, row: int, col: int) -> None:
        def _do() -> None:
            client = self._require_client()
            client.set_cursor_position(row, col)

        self._run(_do)

    def write_text(self, text: str, *, strict_overflow: bool = True) -> None:
        def _do() -> None:
            client = self._require_client()
            self._wait_unlocked_in_worker(client, self.spec.aid_timeout_s)
            _write_text_in_worker(client, text, strict_overflow=strict_overflow)

        self._run(_do)

    def erase_eof(self) -> None:
        def _do() -> None:
            client = self._require_client()
            self._wait_unlocked_in_worker(client, self.spec.aid_timeout_s)
            _erase_eof_in_worker(client)

        self._run(_do)

    def write_at(
        self,
        row: int,
        col: int,
        text: str,
        *,
        erase: bool = True,
        strict_overflow: bool = True,
        field_data_addr: int | None = None,
    ) -> None:
        def _do() -> None:
            client = self._require_client()
            self._wait_unlocked_in_worker(client, self.spec.aid_timeout_s)
            client.set_cursor_position(row, col)
            _require_same_field(client, field_data_addr)
            _require_text_fits(client, text, strict_overflow=strict_overflow)
            if erase:
                _erase_eof_in_worker(client)
            if text:
                _key_data_in_worker(client, text)

        self._run(_do)

    def erase_at(self, row: int, col: int, field_data_addr: int | None = None) -> None:
        def _do() -> None:
            client = self._require_client()
            self._wait_unlocked_in_worker(client, self.spec.aid_timeout_s)
            client.set_cursor_position(row, col)
            _require_same_field(client, field_data_addr)
            _erase_eof_in_worker(client)

        self._run(_do)

    def send_local_key(self, name: str) -> None:
        method_name = _LOCAL_METHODS.get(name.upper())
        if method_name is None:
            raise OpticsError(Code.E0403, message=f"Unknown TN3270 local key '{name}'.")

        def _do() -> None:
            client = self._require_client()
            getattr(client, method_name)()

        self._run(_do)

    def send_aid(self, name: str) -> None:
        method_name = _AID_METHODS.get(name.upper())
        if method_name is None:
            raise OpticsError(Code.E0403, message=f"Unknown TN3270 AID key '{name}'.")

        def _do() -> None:
            client = self._require_client()
            if method_name != "attn":
                self._wait_unlocked_in_worker(client, self.spec.aid_timeout_s)
            getattr(client, method_name)()
            self._wait_unlocked_in_worker(client, self.spec.aid_timeout_s)
            self._settle_in_worker(client)

        self._run(_do)

    def _wait_unlocked_in_worker(self, client: Any, timeout_s: float, setting: str = "aid_timeout_ms") -> None:
        deadline = time.monotonic() + timeout_s
        while client.pwait or client.system_lock_wait:
            self._stop_if_closing()
            if client.seslost:
                self._connected = False
                raise Tn3270SessionLost("TN3270 host disconnected while waiting for keyboard restore.")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise OpticsError(
                    Code.E0405,
                    message=f"Timed out after {timeout_s:.1f}s waiting for TN3270 keyboard unlock.",
                    hint="A busy host, for example during many logons at once, can hold the keyboard longer: "
                    f"raise {setting} in the tn3270 capabilities.",
                )
            client.wait(timeout=min(0.25, remaining))

    def _settle_in_worker(self, client: Any) -> None:
        quiet_s = self.spec.settle_quiet_s
        if quiet_s <= 0:
            return
        deadline = time.monotonic() + self.spec.settle_timeout_s
        sig = (bytes(client.plane_fa), bytes(client.plane_dc), client.curadd)
        stable_since = time.monotonic()
        while time.monotonic() < deadline:
            self._stop_if_closing()
            remaining = min(quiet_s, 0.25, max(0.01, deadline - time.monotonic()))
            client.wait(timeout=remaining)
            if client.seslost:
                self._connected = False
                raise Tn3270SessionLost("TN3270 host disconnected during screen settle.")
            if client.pwait or client.system_lock_wait:
                self._wait_unlocked_in_worker(client, max(0.1, deadline - time.monotonic()), "settle_timeout_ms")
            cur_sig = (bytes(client.plane_fa), bytes(client.plane_dc), client.curadd)
            if cur_sig != sig:
                sig = cur_sig
                stable_since = time.monotonic()
            elif time.monotonic() - stable_since >= quiet_s:
                return
