"""Constants, paths, framing and the broker connection shared by the Optics Chrome Bridge processes."""

from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import json
import os
import pathlib
import re
import secrets
import socket
import struct
import subprocess  # nosec B404
import sys
from typing import Any, BinaryIO

from optics_framework.common.optics_home import optics_home
from optics_framework.common.processes import reap_in_background

HOST_NAME = "org.optics_framework.chrome_bridge"
BROKER_MODULE = "optics_framework.engines.drivers.chrome_bridge.broker"
MAX_MESSAGE_BYTES = 64 * 1024 * 1024
MAX_TO_CHROME_BYTES = 1024 * 1024
_HANDSHAKE_TIMEOUT_S = 5.0
_HANDSHAKE_LINE_BYTES = 4096
_LEADING_ID = re.compile(rb'^\{\s*(?:"type"\s*:\s*"[\w.]+"\s*,\s*)?"id"\s*:\s*"([\w.\-]{1,128})"')


class MessageTooLargeError(ValueError):
    """A message is over a hop's size limit; ``message_id`` is its envelope id when it could be read."""

    def __init__(self, size: int, limit: int, message_id: str | None) -> None:
        super().__init__(f"A {size}-byte message is too large; the limit is {limit} bytes.")
        self.message_id = message_id


class BrokerUnavailableError(OSError):
    """The broker endpoint is missing, unreadable, or answered by a process that is not the broker."""


def bundled_extension_dir() -> pathlib.Path:
    """Path to the MV3 extension assets bundled inside ``optics_framework``."""
    return pathlib.Path(__file__).resolve().parent.parent / "chrome_extension"


@functools.cache
def _bundled_manifest() -> dict[str, Any]:
    return json.loads((bundled_extension_dir() / "manifest.json").read_text(encoding="utf-8"))


BRIDGE_VERSION: str = _bundled_manifest()["version"]


@functools.cache
def extension_id(manifest_path: pathlib.Path | None = None) -> str:
    """Deterministic Chrome extension ID derived from the public key in ``manifest.json``."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path else _bundled_manifest()
    digest = hashlib.sha256(base64.b64decode(manifest["key"])).digest()[:16]
    return "".join(chr(ord("a") + (byte >> 4)) + chr(ord("a") + (byte & 0xF)) for byte in digest)


def state_dir() -> pathlib.Path:
    """Per-user folder for the bridge's files: ``OPTICS_CHROME_BRIDGE_HOME``, else ``<optics home>/chrome-bridge``."""
    override = os.environ.get("OPTICS_CHROME_BRIDGE_HOME")
    return pathlib.Path(override).expanduser() if override else pathlib.Path(optics_home()) / "chrome-bridge"


def installed_extension_dir() -> pathlib.Path:
    """Unpacked extension folder copied out of the wheel so venv upgrades keep the same path."""
    return state_dir() / "extension"


def launcher_path() -> pathlib.Path:
    """The native host launcher that every manifest points at; without it no host may start a broker."""
    return state_dir() / ("native-host-launcher.cmd" if sys.platform == "win32" else "native-host-launcher.sh")


def socket_path() -> pathlib.Path:
    """Unix-domain socket of the singleton broker."""
    override = os.environ.get("OPTICS_CHROME_BRIDGE_SOCKET")
    if override:
        return pathlib.Path(override).expanduser()
    runtime = os.environ.get("XDG_RUNTIME_DIR") or ("" if sys.platform == "win32" else f"/run/user/{os.getuid()}")
    base = pathlib.Path(runtime) if runtime and os.path.isdir(runtime) else state_dir()
    return base / "optics-chrome-bridge.sock"


def endpoint_file() -> pathlib.Path:
    """Port and token file of the loopback TCP broker used where AF_UNIX is missing."""
    override = os.environ.get("OPTICS_CHROME_BRIDGE_ENDPOINT")
    return pathlib.Path(override).expanduser() if override else state_dir() / "broker.json"


def use_unix_socket() -> bool:
    """Whether the broker listens on a Unix socket rather than authenticated loopback TCP."""
    return hasattr(socket, "AF_UNIX") and not os.environ.get("OPTICS_CHROME_BRIDGE_ENDPOINT")


def default_file() -> pathlib.Path:
    """The browser profile chosen with ``optics chrome default`` or the popup, kept across broker restarts."""
    return state_dir() / "default.json"


def lock_file() -> pathlib.Path:
    """File the running broker holds an exclusive lock on for its lifetime."""
    return state_dir() / "broker.lock"


def write_private(path: pathlib.Path, text: str) -> None:
    """Atomically replace ``path`` with ``text`` readable by the current user only."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def detached_popen_kwargs() -> dict[str, Any]:
    """``Popen`` options that let a child outlive the process that started it."""
    if sys.platform == "win32":
        return {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def spawn_broker_detached() -> None:
    """Start the singleton broker detached; ``-P`` and the state folder as cwd keep project files off its path."""
    home = state_dir()
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    reap_in_background(subprocess.Popen(  # nosec B603
        [sys.executable, "-P", "-m", BROKER_MODULE],
        cwd=home,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **detached_popen_kwargs(),
    ))


def encode_line(message: dict[str, Any]) -> bytes:
    """One compact JSON line, the framing between the broker and its peers."""
    return (json.dumps(message, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")


def leading_id(head: bytes) -> str | None:
    """The ``id`` of a JSON envelope (first key, or second after ``type``) from its first bytes, for answering a message too large to parse."""
    match = _LEADING_ID.match(head)
    return match.group(1).decode("ascii") if match else None


def auth_proof(token: str, role: str, nonce: str, port: int) -> str:
    """HMAC proving knowledge of the TCP token, bound to the port the connection uses."""
    return hmac.new(token.encode("utf-8"), f"{role}:{nonce}:{port}".encode("utf-8"), hashlib.sha256).hexdigest()


def _recv_handshake(sock: socket.socket) -> dict[str, Any]:
    line = bytearray()
    while not line.endswith(b"\n"):
        byte = sock.recv(1)
        if not byte or len(line) > _HANDSHAKE_LINE_BYTES:
            raise BrokerUnavailableError("The broker endpoint closed the handshake.")
        line += byte
    try:
        message = json.loads(line)
    except ValueError as exc:
        raise BrokerUnavailableError("The broker endpoint sent a malformed handshake.") from exc
    if not isinstance(message, dict):
        raise BrokerUnavailableError("The broker endpoint sent a malformed handshake.")
    return message


def _authenticate(sock: socket.socket, port: int, token: str) -> None:
    nonce = secrets.token_hex(32)
    sock.sendall(encode_line({"type": "auth", "nonce": nonce}))
    challenge = _recv_handshake(sock)
    if not hmac.compare_digest(str(challenge.get("proof") or ""), auth_proof(token, "server", nonce, port)):
        raise BrokerUnavailableError(f"The process on 127.0.0.1:{port} is not the Optics Chrome Bridge broker.")
    sock.sendall(encode_line({"type": "auth", "proof": auth_proof(token, "client", str(challenge.get("nonce") or ""), port)}))
    if _recv_handshake(sock).get("ok") is not True:
        raise BrokerUnavailableError(f"The broker on 127.0.0.1:{port} refused the handshake.")


def read_endpoint(path: pathlib.Path) -> tuple[int, str, str]:
    """``(port, token, raw text)`` of a TCP endpoint file."""
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        return int(data["port"]), str(data["token"]), raw
    except (ValueError, KeyError, TypeError) as exc:
        raise BrokerUnavailableError(f"{path} is not a broker endpoint file.") from exc


def _forget_endpoint(path: pathlib.Path, raw: str) -> None:
    try:
        if path.read_text(encoding="utf-8") == raw:
            path.unlink()
    except FileNotFoundError:
        return


def open_broker_socket() -> socket.socket:
    """A connection to the broker; over TCP both sides prove the token first, and a failed proof deletes the endpoint file."""
    if use_unix_socket():
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.connect(str(socket_path()))
        except OSError:
            sock.close()
            raise
        return sock
    path = endpoint_file()
    port, token, raw = read_endpoint(path)
    sock = socket.create_connection(("127.0.0.1", port), timeout=_HANDSHAKE_TIMEOUT_S)
    try:
        _authenticate(sock, port, token)
    except BrokerUnavailableError:
        sock.close()
        _forget_endpoint(path, raw)
        raise
    except OSError:
        sock.close()
        raise
    sock.settimeout(None)
    return sock


def _discard_payload(stream: BinaryIO, length: int) -> bytes:
    head = stream.read(min(length, 1024))
    remaining = length - len(head)
    while remaining > 0:
        chunk = stream.read(min(remaining, 1 << 20))
        if not chunk:
            raise EOFError("Truncated native messaging payload")
        remaining -= len(chunk)
    return head


def read_native_message(stream: BinaryIO) -> dict[str, Any] | None:
    """Read one length-prefixed JSON message from Chrome; ``None`` at end of input."""
    header = stream.read(4)
    if not header:
        return None
    if len(header) < 4:
        raise EOFError("Truncated native messaging length header")
    (length,) = struct.unpack("<I", header)
    if length > MAX_MESSAGE_BYTES:
        raise MessageTooLargeError(length, MAX_MESSAGE_BYTES, leading_id(_discard_payload(stream, length)))
    if length == 0:
        raise ValueError("Invalid native message length: 0")
    payload = stream.read(length)
    if len(payload) < length:
        raise EOFError("Truncated native messaging payload")
    data = json.loads(payload.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Native message must be a JSON object")
    return data


def write_native_message(stream: BinaryIO, message: dict[str, Any]) -> None:
    """Write one length-prefixed JSON message to Chrome, refusing one over Chrome's 1 MiB limit."""
    body = json.dumps(message, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(body) > MAX_TO_CHROME_BYTES:
        message_id = message.get("id")
        raise MessageTooLargeError(len(body), MAX_TO_CHROME_BYTES, message_id if isinstance(message_id, str) else None)
    stream.write(struct.pack("<I", len(body)) + body)
    stream.flush()
