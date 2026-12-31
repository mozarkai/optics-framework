"""Synchronous client for the Optics Chrome Bridge broker."""

from __future__ import annotations

import json
import os
import socket
import time
import uuid
from collections.abc import Callable
from typing import Any

from optics_framework.engines.drivers.chrome_bridge.protocol import (
    BRIDGE_VERSION,
    encode_line,
    open_broker_socket,
    spawn_broker_detached,
)

DEFAULT_TIMEOUT_S = 30.0
_START_TIMEOUT_S = 5.0
_VERSION_CHECK_TIMEOUT_S = 3.0
_RETRY_INTERVAL_S = 0.25


class BridgeError(Exception):
    """A failure reported by the broker, a native host or the extension, with its wire ``code`` and extra ``data``."""

    def __init__(self, message: str, *, code: str = "", data: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data or {}


class BridgeNotConnectedError(BridgeError):
    """The broker cannot be reached, or the browser profile the request needs is not connected."""


class BridgeTimeoutError(BridgeError):
    """No reply arrived before the client's deadline."""


class _BrokerUnreachable(BridgeNotConnectedError):
    """The request never reached the broker, so sending it again is safe."""


def _undelivered(exc: BridgeNotConnectedError) -> bool:
    return isinstance(exc, _BrokerUnreachable) or (exc.code == "not_connected" and not exc.data.get("delivered"))


def _error_from_wire(error: Any) -> BridgeError:
    if isinstance(error, dict):
        code = str(error.get("code") or "")
        message = str(error.get("message") or code or "The Optics Chrome Bridge reported an error.")
        data = {key: value for key, value in error.items() if key not in ("code", "message")}
    else:
        code, message, data = "", str(error), {}
    kind = BridgeNotConnectedError if code == "not_connected" else BridgeError
    return kind(message, code=code, data=data)


def _envelope(method: str, params: dict[str, Any] | None = None, target: str | None = None) -> dict[str, Any]:
    envelope: dict[str, Any] = {
        "type": "request",
        "id": f"req-{os.getpid()}-{uuid.uuid4().hex[:12]}",
        "method": method,
        "params": params or {},
    }
    if target:
        envelope["target"] = target
    return envelope


def _reply(sock: socket.socket, envelope: dict[str, Any], deadline: float) -> dict[str, Any]:
    """The reply carrying the request's id, or an id-less error the broker sends for a request it could not read."""
    reader = sock.makefile("rb")
    while True:
        sock.settimeout(max(0.01, deadline - time.monotonic()))
        raw = reader.readline()
        if not raw:
            raise BridgeNotConnectedError(f"The Optics Chrome Bridge broker closed the connection during {envelope['method']}.")
        reply = json.loads(raw)
        if isinstance(reply, dict) and (reply.get("id") == envelope["id"] or (reply.get("id") is None and reply.get("error"))):
            return reply


def _exchange(sock: socket.socket, envelope: dict[str, Any], timeout_s: float) -> Any:
    """Send one request on ``sock`` and return its result."""
    method = envelope["method"]
    try:
        sock.settimeout(timeout_s)
        sock.sendall(encode_line(envelope))
        reply = _reply(sock, envelope, time.monotonic() + timeout_s)
    except TimeoutError as exc:
        raise BridgeTimeoutError(f"No reply to {method} within {timeout_s:g} s.") from exc
    except OSError as exc:
        raise BridgeNotConnectedError(f"The connection to the Optics Chrome Bridge broker failed during {method}.") from exc
    except ValueError as exc:
        raise BridgeError(f"The Optics Chrome Bridge broker sent a reply to {method} that is not JSON.", code="internal") from exc
    if reply.get("error"):
        raise _error_from_wire(reply["error"])
    return reply.get("result")


class BridgeClient:
    """Request/response client of the local singleton broker; starts it when ``auto_start`` is on."""

    def __init__(self, *, auto_start: bool = True) -> None:
        self.auto_start = auto_start
        self._version_checked = False
        self._replaced_broker = False

    def _connect(self) -> socket.socket:
        try:
            return open_broker_socket()
        except OSError as exc:
            if not self.auto_start:
                raise _BrokerUnreachable("The Optics Chrome Bridge broker is not running.") from exc
        try:
            spawn_broker_detached()
        except OSError as exc:
            raise _BrokerUnreachable("Could not start the Optics Chrome Bridge broker.") from exc
        deadline = time.monotonic() + _START_TIMEOUT_S
        while True:
            time.sleep(0.1)
            try:
                return open_broker_socket()
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise _BrokerUnreachable(f"The Optics Chrome Bridge broker did not start within {_START_TIMEOUT_S:g} s.") from exc

    def _stale_broker_pid(self, sock: socket.socket) -> int | None:
        """``None`` when the broker runs this version; otherwise ask it to stop and return its pid."""
        health = _exchange(sock, _envelope("bridge.health"), _VERSION_CHECK_TIMEOUT_S)
        version, pid = health.get("bridgeVersion"), health.get("pid")
        if version == BRIDGE_VERSION:
            return None
        skew = BridgeError(
            f"The Optics Chrome Bridge broker (pid {pid}) runs version {version}; this Optics needs {BRIDGE_VERSION}.",
            code="version_skew",
        )
        if self._replaced_broker:
            raise skew
        try:
            _exchange(sock, _envelope("bridge.shutdown"), _VERSION_CHECK_TIMEOUT_S)
        except BridgeError as exc:
            raise skew from exc
        self._replaced_broker = True
        return pid if isinstance(pid, int) else 0

    def _open(self) -> socket.socket:
        while True:
            sock = self._connect()
            if self._version_checked or not self.auto_start:
                return sock
            try:
                stale_pid = self._stale_broker_pid(sock)
            except BridgeError:
                sock.close()
                raise
            if stale_pid is None:
                self._version_checked = True
                return sock
            sock.close()
            wait_for_broker_stop(stale_pid, _START_TIMEOUT_S)

    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        target: str | None = None,
        reconnect_timeout_s: float = 0.0,
        before_send: Callable[[], None] | None = None,
    ) -> Any:
        """Send one RPC and return its result; a pinned ``target`` that is away is retried for ``reconnect_timeout_s``."""
        envelope = _envelope(method, params, target)
        retry_until = time.monotonic() + reconnect_timeout_s
        while True:
            try:
                with self._open() as sock:
                    if before_send is not None:
                        before_send()
                    return _exchange(sock, envelope, timeout_s)
            except BridgeNotConnectedError as exc:
                if not (target and _undelivered(exc) and time.monotonic() < retry_until):
                    raise
            time.sleep(_RETRY_INTERVAL_S)

    def health(self, timeout_s: float = 3.0) -> dict[str, Any]:
        return self.request("bridge.health", timeout_s=timeout_s)

    def connections(self, timeout_s: float = 3.0) -> list[dict[str, Any]]:
        return list(self.request("bridge.connections", timeout_s=timeout_s)["connections"])

    def set_default(self, target: str) -> dict[str, Any]:
        return self.request("bridge.setDefault", {"target": target}, timeout_s=5.0)

    def acquire_lock(self, tab_id: int, *, target: str, ttl_ms: int = 60_000) -> str:
        """Lock ``tab_id`` of ``target`` for this process; raises ``BridgeError`` with code ``locked`` when another run holds it."""
        params = {"tabId": tab_id, "target": target, "ownerPid": os.getpid(), "ttlMs": ttl_ms}
        return str(self.request("locks.acquire", params, timeout_s=5.0)["lockId"])

    def release_lock(self, tab_id: int, lock_id: str) -> bool:
        return bool(self.request("locks.release", {"tabId": tab_id, "lockId": lock_id}, timeout_s=5.0)["released"])

    def reload_extensions(self) -> int:
        """Ask every connected extension to reload itself; returns how many were asked."""
        return int(self.request("bridge.reloadExtensions", timeout_s=5.0)["reloaded"])

    def shutdown(self) -> None:
        self.request("bridge.shutdown", timeout_s=5.0)


def wait_for_broker_stop(pid: int, timeout_s: float) -> bool:
    """Wait until the broker ``pid`` stops answering; True once nothing or another broker answers, False at the deadline."""
    client = BridgeClient(auto_start=False)
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            if client.health(timeout_s=1.0).get("pid") != pid:
                return True
        except BridgeNotConnectedError:
            return True
        except BridgeTimeoutError:
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
