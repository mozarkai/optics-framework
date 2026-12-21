"""Singleton local broker between Optics clients and the browser profiles connected through native hosts."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import os
import pathlib
import secrets
import signal
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from optics_framework.common.processes import pid_alive, pid_ended
from optics_framework.engines.drivers.chrome_bridge.protocol import (
    BRIDGE_VERSION,
    MAX_MESSAGE_BYTES,
    MAX_TO_CHROME_BYTES,
    MessageTooLargeError,
    auth_proof,
    default_file,
    encode_line,
    endpoint_file,
    leading_id,
    lock_file,
    open_broker_socket,
    socket_path,
    state_dir,
    use_unix_socket,
    write_private,
)

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

LOCKED_METHODS = frozenset({
    "tabs.select",
    "tabs.close",
    "tabs.back",
    "tabs.own",
    "tabs.disown",
    "page.navigate",
    "page.click",
    "page.type",
    "page.clear",
    "page.selectOption",
    "page.scroll",
    "page.executeScript",
    "cdp.click",
    "cdp.longPress",
    "cdp.drag",
    "cdp.key",
    "cdp.type",
    "cdp.wheel",
    "cdp.uploadFiles",
    "cdp.hold",
    "cdp.release",
    "dialog.arm",
    "dialog.disarm",
    # A tab's response capture is the run's that holds it: another run neither resets nor reads it.
    "network.arm",
    "network.take",
    "network.body",
})
IDLE_EXIT_S = 600.0
_WATCH_S = 5.0
# the extension has not finished with the tab, so the broker asks again; any other answer ends the hand back
_STILL_LEFT = frozenset({"timeout", "control_disabled"})
_STOP_GRACE_S = 2.0
_PREDECESSOR_EXIT_S = _STOP_GRACE_S + 2.0
_HANDSHAKE_TIMEOUT_S = 5.0
_MIN_TARGET_PREFIX = 6
_MAX_PID = 2**31 - 1
_LOCK_TTL_RANGE_MS = (1000, 30 * 60 * 1000)


class RequestError(Exception):
    """A request the broker answers with a wire error ``code`` and extra fields."""

    def __init__(self, code: str, message: str, **data: Any) -> None:
        super().__init__(message)
        self.code = code
        self.data = data

    def wire(self) -> dict[str, Any]:
        return {"code": self.code, "message": str(self), **self.data}


class _HandingBack(Exception):
    """the tab a request is for is on its way back from a killed run, so the request waits for that."""

    def __init__(self, key: tuple[str, int]) -> None:
        super().__init__(key)
        self.key = key


@dataclass
class TabLock:
    lock_id: str
    owner_pid: int
    ttl_s: float
    expires_at: float
    ended: bool = False  # the watch saw the owner end, also when nothing reaped it

    def held(self) -> bool:
        return self.expires_at > time.monotonic() and not self.left()

    def left(self) -> bool:
        return self.ended or not pid_alive(self.owner_pid)

    def extend(self) -> None:
        self.expires_at = time.monotonic() + self.ttl_s


@dataclass
class ExtensionConnection:
    instance_id: str
    writer: asyncio.StreamWriter
    browser: str
    browser_name: str
    label: str
    version: str
    tabs_count: int
    profile_email: str
    connected_order: int
    control_enabled: bool = True
    browser_pid: int = 0

    def as_dict(self, *, is_default: bool) -> dict[str, Any]:
        row: dict[str, Any] = {
            "instanceId": self.instance_id,
            "label": self.label,
            "browser": self.browser,
            "browserName": self.browser_name,
            "version": self.version,
            "tabsCount": self.tabs_count,
            "isDefault": is_default,
            "controlEnabled": self.control_enabled,
        }
        if self.profile_email:
            row["profileEmail"] = self.profile_email
        if self.browser_pid:
            row["browserPid"] = self.browser_pid
        return row


def _send_line(writer: asyncio.StreamWriter, payload: dict[str, Any]) -> None:
    if not writer.is_closing():
        writer.write(encode_line(payload))


def _error_reply(req_id: Any, error: RequestError) -> dict[str, Any]:
    return {"type": "response", "id": req_id, "error": error.wire()}


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _int_param(params: dict[str, Any], key: str, default: int | None = None) -> int:
    value = params.get(key, default)
    if not _is_int(value):
        raise RequestError("bad_request", f"'{key}' must be an integer.")
    return value


def _aimed(msg: dict[str, Any], instance_id: str) -> dict[str, Any]:
    """``msg`` for the profile it was resolved to, so one that waits does not follow a new default to another profile."""
    if msg["method"] == "locks.acquire":
        return {**msg, "params": {**msg.get("params", {}), "target": instance_id}}
    return {**msg, "target": instance_id}


def _locked(tab_id: int, lock: TabLock) -> RequestError:
    return RequestError("locked", f"Tab {tab_id} is in use by another Optics run (pid {lock.owner_pid}).", ownerPid=lock.owner_pid)


def _load_default(path: pathlib.Path) -> str | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8")).get("instanceId")
    except FileNotFoundError:
        return None
    except (ValueError, AttributeError):
        path.unlink(missing_ok=True)
        return None
    return value if isinstance(value, str) and value else None


async def _read_line(reader: asyncio.StreamReader) -> bytes:
    """The next line, ``b""`` at EOF; a line over the stream limit is skipped and raises ``MessageTooLargeError``."""
    try:
        return await reader.readuntil(b"\n")
    except asyncio.IncompleteReadError as exc:
        return exc.partial
    except asyncio.LimitOverrunError as exc:
        head = await reader.readexactly(exc.consumed)
    size = len(head)
    while True:
        try:
            size += len(await reader.readuntil(b"\n"))
            break
        except asyncio.IncompleteReadError as exc:
            size += len(exc.partial)
            break
        except asyncio.LimitOverrunError as exc:
            size += len(await reader.readexactly(exc.consumed))
    raise MessageTooLargeError(size, MAX_MESSAGE_BYTES, leading_id(head[:1024]))


def _decode(raw: bytes) -> dict[str, Any] | None:
    try:
        message = json.loads(raw)
    except ValueError:
        return None
    return message if isinstance(message, dict) else None


class ChromeBridgeBroker:
    """Routes client requests to connected browser profiles, holds tab locks and the default profile."""

    def __init__(self, *, auth_token: str | None = None) -> None:
        self.auth_token = auth_token
        self.stop = asyncio.Event()
        self.extensions: dict[str, ExtensionConnection] = {}
        self.default_instance_id: str | None = None
        self._explicit_default = _load_default(default_file())
        self._instance_of: dict[asyncio.StreamWriter, str] = {}
        self._streams: set[asyncio.StreamWriter] = set()
        self._pending: dict[str, tuple[asyncio.StreamWriter, str]] = {}
        self._locks: dict[tuple[str, int], TabLock] = {}
        # the tabs of killed runs that the extension is handing back, by request id, and the requests that wait for them
        self._handing_back: dict[str, tuple[str, int]] = {}
        self._waiting: list[tuple[tuple[str, int], asyncio.StreamWriter, dict[str, Any]]] = []
        self._connect_seq = 0
        self._idle_since = time.monotonic()
        self._methods: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "bridge.health": self._health,
            "bridge.connections": self._connections,
            "bridge.setDefault": self._set_default,
            "bridge.reloadExtensions": self._reload_extensions,
            "bridge.shutdown": self._shutdown,
            "locks.acquire": self._acquire_lock,
            "locks.release": self._release_lock,
        }

    def resolve(self, target: Any) -> ExtensionConnection:
        """The connection for an exact instance id or a unique prefix of six or more characters, else the default."""
        if target is not None and not isinstance(target, str):
            raise RequestError("bad_request", "'target' must be a string.")
        if not self.extensions:
            raise RequestError("not_connected", "No browser profile is connected to the Optics Chrome Bridge.")
        if not target:
            return self.extensions[str(self.default_instance_id)]
        wanted = target.strip()
        return self.extensions.get(wanted) or self._by_prefix(wanted)

    def _by_prefix(self, prefix: str) -> ExtensionConnection:
        hits = [conn for inst_id, conn in self.extensions.items() if len(prefix) >= _MIN_TARGET_PREFIX and inst_id.startswith(prefix)]
        if len(hits) == 1:
            return hits[0]
        if hits:
            candidates = sorted(conn.instance_id for conn in hits)
            raise RequestError(
                "ambiguous_target",
                f"'{prefix}' matches {len(hits)} connected browser profiles: {', '.join(candidates)}.",
                candidates=candidates,
            )
        raise RequestError("not_connected", f"Browser profile '{prefix}' is not connected to the Optics Chrome Bridge.")

    def _ordered(self) -> list[ExtensionConnection]:
        return sorted(self.extensions.values(), key=lambda conn: conn.connected_order, reverse=True)

    def _choose_default(self) -> bool:
        """Keep the explicit default while it is connected, else the current one, else the newest; True when it changed."""
        if self._explicit_default in self.extensions:
            chosen = self._explicit_default
        elif self.default_instance_id in self.extensions:
            chosen = self.default_instance_id
        else:
            chosen = self._ordered()[0].instance_id if self.extensions else None
        changed = chosen != self.default_instance_id
        self.default_instance_id = chosen
        return changed

    def _announce_default(self) -> None:
        for conn in self.extensions.values():
            _send_line(conn.writer, {"type": "broker.defaultChanged", "defaultInstanceId": self.default_instance_id})

    def _refresh_default(self) -> None:
        if self._choose_default():
            self._announce_default()

    def _make_default(self, instance_id: str) -> None:
        write_private(default_file(), json.dumps({"instanceId": instance_id}))
        self._explicit_default = instance_id
        self._refresh_default()

    def _rows(self) -> list[dict[str, Any]]:
        return [conn.as_dict(is_default=conn.instance_id == self.default_instance_id) for conn in self._ordered()]

    def _health(self, _params: dict[str, Any]) -> dict[str, Any]:
        return {
            "pid": os.getpid(),
            "bridgeVersion": BRIDGE_VERSION,
            "extensionConnected": bool(self.extensions),
            "defaultInstanceId": self.default_instance_id,
            "connections": self._rows(),
        }

    def _connections(self, _params: dict[str, Any]) -> dict[str, Any]:
        return {"defaultInstanceId": self.default_instance_id, "connections": self._rows()}

    def _set_default(self, params: dict[str, Any]) -> dict[str, Any]:
        target = params.get("target")
        if not isinstance(target, str) or not target.strip():
            raise RequestError("bad_request", "bridge.setDefault needs a 'target' instance id.")
        conn = self.resolve(target)
        self._make_default(conn.instance_id)
        return conn.as_dict(is_default=True)

    def _reload_extensions(self, _params: dict[str, Any]) -> dict[str, Any]:
        for conn in self.extensions.values():
            _send_line(conn.writer, {"id": f"broker-reload-{secrets.token_hex(6)}", "method": "bridge.reload", "params": {}})
        return {"reloaded": len(self.extensions)}

    def _shutdown(self, _params: dict[str, Any]) -> dict[str, Any]:
        self.stop.set()
        return {"stopping": True}

    def _held_lock(self, key: tuple[str, int]) -> TabLock | None:
        """The lock that holds the tab now; one that lapsed stays on record while its owner lives, and that owner's next call renews it."""
        lock = self._locks.get(key)
        if lock is None or lock.held():
            return lock
        if lock.left():
            self._hand_back(key)
        return None

    def _hand_back(self, key: tuple[str, int]) -> None:
        """a killed run ran no teardown, so the extension takes what it left off its tab; its lock stays on record until
        that is done, so a profile that is away is asked once it is back."""
        conn = self.extensions.get(key[0])
        if conn is None or key in self._handing_back.values():
            return
        req_id = f"broker-disown-{secrets.token_hex(6)}"
        self._handing_back[req_id] = key
        _send_line(conn.writer, {"id": req_id, "method": "tabs.disown", "params": {"tabId": key[1]}})

    def _handed_back(self, key: tuple[str, int], reply: dict[str, Any]) -> None:
        error = reply.get("error") or {}
        if error.get("code") not in _STILL_LEFT:
            self._locks.pop(key, None)
            error = {}
        self._resume_waiting(key, error)

    def _resume_waiting(self, key: tuple[str, int], error: dict[str, Any]) -> None:
        """the requests that waited for the tab run now, or get the error that keeps it from coming back."""
        waiting = [(writer, msg) for waited, writer, msg in self._waiting if waited == key]
        self._waiting = [entry for entry in self._waiting if entry[0] != key]
        for writer, msg in waiting:
            if error:
                _send_line(writer, {"type": "response", "id": msg.get("id"), "error": error})
            else:
                self._handle_request(writer, msg)

    def _wait_for_hand_back(self, key: tuple[str, int]) -> None:
        if key in self._handing_back.values():
            raise _HandingBack(key)

    def _acquire_lock(self, params: dict[str, Any]) -> dict[str, Any]:
        conn = self.resolve(params.get("target"))
        tab_id, owner_pid = _int_param(params, "tabId"), _int_param(params, "ownerPid")
        if not 0 < owner_pid <= _MAX_PID:
            # a pid the system cannot look up would end the watch of every profile
            raise RequestError("bad_request", "'ownerPid' must be a process id.")
        low, high = _LOCK_TTL_RANGE_MS
        ttl_s = max(low, min(high, _int_param(params, "ttlMs", 60_000))) / 1000.0
        key = (conn.instance_id, tab_id)
        holder = self._held_lock(key)
        if holder is not None:
            raise _locked(tab_id, holder)
        self._wait_for_hand_back(key)
        lock = TabLock(lock_id=secrets.token_hex(16), owner_pid=owner_pid, ttl_s=ttl_s, expires_at=time.monotonic() + ttl_s)
        self._locks[key] = lock
        return {"lockId": lock.lock_id}

    def _release_lock(self, params: dict[str, Any]) -> dict[str, Any]:
        tab_id, lock_id = _int_param(params, "tabId"), str(params.get("lockId") or "")
        match = next(
            (key for key, lock in self._locks.items() if key[1] == tab_id and hmac.compare_digest(lock.lock_id, lock_id)),
            None,
        )
        if match is None:
            return {"released": False}
        del self._locks[match]
        return {"released": True}

    def _any_held_lock(self, instance_id: str) -> tuple[int, TabLock] | None:
        for key in self._locks:
            if key[0] == instance_id and (held := self._held_lock(key)) is not None:
                return key[1], held
        return None

    def _check_missing_tab_id(self, instance_id: str, method: str, tab_id: Any) -> None:
        if method not in LOCKED_METHODS:
            return
        if tab_id is not None:
            raise RequestError("bad_request", "'tabId' must be an integer.")
        if (held := self._any_held_lock(instance_id)) is not None:
            raise _locked(held[0], held[1])
        for key in self._handing_back.values():
            if key[0] == instance_id:
                raise _HandingBack(key)

    def _check_lock(self, instance_id: str, method: str, params: dict[str, Any]) -> None:
        tab_id = params.get("tabId")
        if not _is_int(tab_id):
            self._check_missing_tab_id(instance_id, method, tab_id)
            return
        key = (instance_id, tab_id)
        held = self._held_lock(key)
        lock = self._locks.get(key)
        if lock is not None and hmac.compare_digest(lock.lock_id, str(params.get("lockId") or "")):
            lock.extend()
        elif method in LOCKED_METHODS:
            if held is not None:
                raise _locked(tab_id, held)
            self._wait_for_hand_back(key)

    def _hello_refusal(self, writer: asyncio.StreamWriter, inst_id: Any) -> RequestError | None:
        if not isinstance(inst_id, str) or not inst_id:
            return RequestError("bad_request", "hello needs an instanceId.")
        holder = self.extensions.get(inst_id)
        if holder is not None and holder.writer is not writer:
            return RequestError("duplicate_instance", f"Browser profile '{inst_id}' is already connected.")
        return None

    def _connection_from_hello(self, writer: asyncio.StreamWriter, inst_id: str, msg: dict[str, Any]) -> ExtensionConnection:
        self._connect_seq += 1
        return ExtensionConnection(
            instance_id=inst_id,
            writer=writer,
            browser=str(msg.get("browser") or "chromium"),
            browser_name=str(msg.get("browserName") or "Chromium"),
            label=str(msg.get("label") or ""),
            version=str(msg.get("version") or ""),
            tabs_count=msg["tabsCount"] if _is_int(msg.get("tabsCount")) else 0,
            profile_email=str(msg.get("profileEmail") or ""),
            connected_order=self._connect_seq,
            control_enabled=msg.get("controlEnabled") is not False,
            browser_pid=msg["browserPid"] if _is_int(msg.get("browserPid")) else 0,
        )

    def _register(self, writer: asyncio.StreamWriter, msg: dict[str, Any]) -> None:
        inst_id = msg.get("instanceId")
        refusal = self._hello_refusal(writer, inst_id)
        if refusal is not None:
            _send_line(writer, {"type": "broker.ack", "ok": False, "error": refusal.wire()})
            writer.close()
            return
        previous = self._instance_of.get(writer)
        if previous is not None and previous != inst_id:
            self._drop_instance(previous)
        conn = self._connection_from_hello(writer, inst_id, msg)
        self.extensions[inst_id] = conn
        self._instance_of[writer] = inst_id
        changed = self._choose_default()
        _send_line(writer, {
            "type": "broker.ack",
            "ok": True,
            "browserName": conn.browser_name,
            "isDefault": self.default_instance_id == inst_id,
            "bridgeVersion": BRIDGE_VERSION,
        })
        if changed:
            self._announce_default()

    def _drop_instance(self, inst_id: str) -> None:
        self.extensions.pop(inst_id, None)
        cut = [req_id for req_id, key in self._handing_back.items() if key[0] == inst_id]
        cut_keys = [self._handing_back.pop(req_id) for req_id in cut]
        gone = RequestError("not_connected", "The browser profile disconnected before it answered.", delivered=True)
        dropped = [req_id for req_id, (_, target_id) in self._pending.items() if target_id == inst_id]
        for req_id in dropped:
            requester = self._pending.pop(req_id)[0]
            _send_line(requester, _error_reply(req_id, gone))
        self._refresh_default()
        unsent = RequestError("not_connected", "The browser profile disconnected before the tab was handed back.", delivered=False)
        for key in cut_keys:
            self._resume_waiting(key, unsent.wire())

    def _deliver(self, req_id: Any, reply: dict[str, Any]) -> None:
        if isinstance(req_id, str) and (key := self._handing_back.pop(req_id, None)) is not None:
            self._handed_back(key, reply)
            return
        pending = self._pending.pop(req_id, None) if isinstance(req_id, str) else None
        if pending is not None:
            _send_line(pending[0], reply)

    def _handle_extension(self, writer: asyncio.StreamWriter, msg: dict[str, Any]) -> None:
        mtype = msg.get("type")
        if mtype == "hello":
            self._register(writer, msg)
        elif mtype == "response":
            self._deliver(msg.get("id"), msg)
        elif (inst_id := self._instance_of.get(writer)) is not None:
            if mtype == "profile.update":
                conn = self.extensions[inst_id]
                if "label" in msg:
                    conn.label = str(msg.get("label") or "")
                if "controlEnabled" in msg:
                    conn.control_enabled = msg.get("controlEnabled") is not False
            elif mtype == "profile.makeDefault":
                self._make_default(inst_id)

    def _answer(self, writer: asyncio.StreamWriter, msg: dict[str, Any]) -> dict[str, Any] | None:
        req_id, method, params = msg.get("id"), msg.get("method"), msg.get("params", {})
        if msg.get("type") != "request" or not isinstance(req_id, str) or not isinstance(method, str) or not isinstance(params, dict):
            raise RequestError("bad_request", "Expected a request with a string id, a method and object params.")
        handler = self._methods.get(method)
        if handler is not None:
            return {"type": "response", "id": req_id, "result": handler(params)}
        if req_id in self._pending:
            raise RequestError("bad_request", f"Request id '{req_id}' is already waiting for a reply.")
        conn = self.resolve(msg.get("target"))
        self._check_lock(conn.instance_id, method, params)
        line = encode_line({"id": req_id, "method": method, "params": params})
        if len(line) > MAX_TO_CHROME_BYTES:
            raise RequestError("message_too_large", f"A {len(line)}-byte request is too large; Chrome accepts {MAX_TO_CHROME_BYTES} bytes.")
        self._pending[req_id] = (writer, conn.instance_id)
        if not conn.writer.is_closing():
            conn.writer.write(line)
        return None

    def _handle_request(self, writer: asyncio.StreamWriter, msg: dict[str, Any]) -> None:
        try:
            reply = self._answer(writer, msg)
        except _HandingBack as wait:
            self._waiting.append((wait.key, writer, _aimed(msg, wait.key[0])))
            return
        except RequestError as exc:
            reply = _error_reply(msg.get("id"), exc)
        if reply is not None:
            _send_line(writer, reply)

    def _refuse_oversized(self, writer: asyncio.StreamWriter, exc: MessageTooLargeError, *, from_extension: bool) -> None:
        error = _error_reply(exc.message_id, RequestError("message_too_large", str(exc)))
        if from_extension:
            self._deliver(exc.message_id, error)
        else:
            _send_line(writer, error)

    async def _authenticate(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> bool:
        token, port = str(self.auth_token), writer.get_extra_info("sockname")[1]
        server_nonce = secrets.token_hex(32)
        try:
            nonce = (_decode(await asyncio.wait_for(reader.readline(), _HANDSHAKE_TIMEOUT_S)) or {}).get("nonce")
            if not isinstance(nonce, str) or not nonce:
                return False
            _send_line(writer, {"type": "auth", "proof": auth_proof(token, "server", nonce, port), "nonce": server_nonce})
            reply = _decode(await asyncio.wait_for(reader.readline(), _HANDSHAKE_TIMEOUT_S)) or {}
        except (TimeoutError, ValueError):
            return False
        if not hmac.compare_digest(str(reply.get("proof") or ""), auth_proof(token, "client", server_nonce, port)):
            return False
        _send_line(writer, {"type": "auth", "ok": True})
        return True

    async def _serve_stream(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        from_extension = False
        while True:
            try:
                raw = await _read_line(reader)
            except MessageTooLargeError as exc:
                self._refuse_oversized(writer, exc, from_extension=from_extension)
                continue
            if not raw:
                return
            msg = _decode(raw) or {}
            from_extension = from_extension or (msg.get("type") == "hello" and msg.get("role") == "extension-host")
            (self._handle_extension if from_extension else self._handle_request)(writer, msg)
            await writer.drain()

    async def handle_stream(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._streams.add(writer)
        try:
            if self.auth_token is None or await self._authenticate(reader, writer):
                await self._serve_stream(reader, writer)
        except ConnectionError:
            pass
        finally:
            self._on_disconnect(writer)
            writer.close()

    def _on_disconnect(self, writer: asyncio.StreamWriter) -> None:
        self._streams.discard(writer)
        inst_id = self._instance_of.pop(writer, None)
        if inst_id is not None:
            self._drop_instance(inst_id)
        for req_id in [req_id for req_id, (requester, _) in self._pending.items() if requester is writer]:
            del self._pending[req_id]
        self._waiting = [entry for entry in self._waiting if entry[1] is not writer]
        if not self._streams:
            self._idle_since = time.monotonic()

    async def _watch(self) -> None:
        while not self.stop.is_set():
            await asyncio.sleep(_WATCH_S)
            owners = {lock.owner_pid for lock in self._locks.values()}
            gone = await asyncio.to_thread(lambda pids: {pid for pid in pids if pid_ended(pid)}, owners)
            for key, lock in self._locks.items():
                lock.ended = lock.ended or lock.owner_pid in gone
                self._held_lock(key)
            if not self._streams and time.monotonic() - self._idle_since >= IDLE_EXIT_S:
                self.stop.set()

    async def serve(self, server: asyncio.AbstractServer) -> None:
        """Serve until SIGTERM, SIGINT, ``bridge.shutdown`` or ten idle minutes, then close every connection."""
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, self.stop.set)
        watch = asyncio.create_task(self._watch())
        await self.stop.wait()
        watch.cancel()
        server.close()
        for writer in self._streams:
            writer.close()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(server.wait_closed(), _STOP_GRACE_S)


def _try_lock(fd: int) -> bool:
    if sys.platform == "win32":
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _take_lock(fd: int) -> bool:
    """Take the singleton lock, waiting while its holder no longer answers: that broker is stopping but has not exited."""
    deadline = time.monotonic() + _PREDECESSOR_EXIT_S
    while not _try_lock(fd):
        if time.monotonic() >= deadline or _broker_answers():
            return False
        time.sleep(0.1)
    return True


@contextlib.contextmanager
def _singleton_lock(path: pathlib.Path) -> Iterator[bool]:
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        yield _take_lock(fd)
    finally:
        os.close(fd)


def wait_for_lock_release(timeout_s: float) -> bool:
    """Wait until no broker process holds the singleton lock, which it releases only by exiting; False at the deadline."""
    deadline = time.monotonic() + timeout_s
    while True:
        fd = os.open(lock_file(), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if _try_lock(fd):
                return True
        finally:
            os.close(fd)
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


def _broker_answers() -> bool:
    try:
        open_broker_socket().close()
    except OSError:
        return False
    return True


async def _bind_unix(broker: ChromeBridgeBroker) -> tuple[asyncio.AbstractServer, Callable[[], None]]:
    path = socket_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    server = await asyncio.start_unix_server(broker.handle_stream, path=str(path), limit=MAX_MESSAGE_BYTES)
    os.chmod(path, 0o600)
    inode = path.stat().st_ino

    def unlink_own_socket() -> None:
        with contextlib.suppress(FileNotFoundError):
            if path.stat().st_ino == inode:
                path.unlink()

    return server, unlink_own_socket


async def _bind_tcp(broker: ChromeBridgeBroker) -> tuple[asyncio.AbstractServer, Callable[[], None]]:
    path = endpoint_file()
    server = await asyncio.start_server(broker.handle_stream, host="127.0.0.1", port=0, limit=MAX_MESSAGE_BYTES)
    record = json.dumps({"port": server.sockets[0].getsockname()[1], "token": broker.auth_token})
    write_private(path, record)

    def unlink_own_endpoint() -> None:
        with contextlib.suppress(FileNotFoundError):
            if path.read_text(encoding="utf-8") == record:
                path.unlink()

    return server, unlink_own_endpoint


async def run_broker() -> None:
    """Bind the broker endpoint and serve; the caller holds the singleton lock."""
    unix = use_unix_socket()
    broker = ChromeBridgeBroker(auth_token=None if unix else secrets.token_hex(32))
    server, cleanup = await (_bind_unix(broker) if unix else _bind_tcp(broker))
    try:
        await broker.serve(server)
    finally:
        cleanup()


def main() -> None:
    state_dir().mkdir(parents=True, exist_ok=True, mode=0o700)
    with _singleton_lock(lock_file()) as owned:
        if owned and not _broker_answers():
            asyncio.run(run_broker())


if __name__ == "__main__":
    main()
