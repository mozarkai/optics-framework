"""Isolation for the Chrome Bridge tests: a temp home and broker address, a recorded launch boundary and fake extension hosts."""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import shutil
import signal
import socket
import subprocess  # nosec B404
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import pytest

from optics_framework.engines.drivers.chrome_bridge import browsers, protocol
from optics_framework.engines.drivers.chrome_bridge.client import BridgeClient, BridgeError
from tests.conftest import set_home, wait_until

HAS_AF_UNIX = hasattr(socket, "AF_UNIX")
BRIDGE_MODULES = ("chrome_bridge.broker", "chrome_bridge.native_host")
READ_ONLY_TOOLS = frozenset({"ps", "pgrep", "tasklist", "tasklist.exe"})
CLIPBOARD_TOOLS = frozenset({"pbcopy", "clip", "clip.exe", "wl-copy", "xclip", "xsel"})
SESSION_PROBE = "systemctl"
REAL_POPEN = subprocess.Popen
REAL_RESOLVE_BINARY = browsers.resolve_binary
EXTENSION_ENTRY = {"state": 1, "path": "extension"}


def pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        out = REAL_POPEN(["tasklist", "/FI", f"PID eq {pid}", "/NH"], stdout=subprocess.PIPE, text=True).communicate()[0]
        return str(pid) in out
    out = REAL_POPEN(["ps", "-o", "stat=", "-p", str(pid)], stdout=subprocess.PIPE, text=True).communicate()[0].strip()
    return bool(out) and not out.startswith("Z")


def kill_pid(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL if sys.platform != "win32" else signal.SIGTERM)
    except OSError:
        return


def bridge_pids(ancestor: int | None = None) -> set[int]:
    """Pids of broker and native host processes that descend from ``ancestor``, by default this test process (POSIX only)."""
    if sys.platform == "win32":
        return set()
    # Linux ps cuts each line at 80 columns when its output is a pipe; -ww keeps the module name in it.
    out = REAL_POPEN(["ps", "-Awwo", "pid=,ppid=,args="], stdout=subprocess.PIPE, text=True).communicate()[0]
    parents: dict[int, int] = {}
    bridge: set[int] = set()
    for line in out.splitlines():
        fields = line.split(None, 2)
        if len(fields) < 3:
            continue
        pid, ppid, args = fields
        parents[int(pid)] = int(ppid)
        if any(module in args for module in BRIDGE_MODULES):
            bridge.add(int(pid))
    return {pid for pid in bridge if _descends_from(pid, ancestor or os.getpid(), parents)}


def _descends_from(pid: int, ancestor: int, parents: dict[int, int]) -> bool:
    seen: set[int] = set()
    while pid in parents and pid not in seen:
        seen.add(pid)
        pid = parents[pid]
        if pid == ancestor:
            return True
    return False


def chrome_user_data(home: pathlib.Path, platform: str = sys.platform) -> pathlib.Path:
    """Google Chrome's user data folder as Chromium's docs/user_data_dir.md gives it."""
    if platform == "darwin":
        return home / "Library" / "Application Support" / "Google" / "Chrome"
    if platform == "win32":
        return home / "AppData" / "Local" / "Google" / "Chrome" / "User Data"
    return home / ".config" / "google-chrome"


def chrome_binary(home: pathlib.Path, platform: str = sys.platform) -> pathlib.Path:
    """Google Chrome's executable in a per-user install, where browser detection looks for it."""
    if platform == "darwin":
        return home / "Applications" / "Google Chrome.app" / "Contents" / "MacOS" / "Google Chrome"
    if platform == "win32":
        return home / "AppData" / "Local" / "Google" / "Chrome" / "Application" / "chrome.exe"
    return home / "bin" / "google-chrome"


def seed_profiles(user_data: pathlib.Path, profiles: dict[str, tuple[str, str, dict[str, Any] | None]]) -> None:
    """Write ``Local State`` and each profile's ``Secure Preferences``; a ``None`` entry means no Optics extension."""
    user_data.mkdir(parents=True, exist_ok=True)
    cache = {directory: {"name": name, "user_name": email} for directory, (name, email, _) in profiles.items()}
    (user_data / "Local State").write_text(json.dumps({"profile": {"info_cache": cache}}), encoding="utf-8")
    for directory, (_, _, entry) in profiles.items():
        folder = user_data / directory
        folder.mkdir(parents=True, exist_ok=True)
        settings = {protocol.extension_id(): entry} if entry is not None else {}
        prefs = {"extensions": {"settings": settings}}
        (folder / "Secure Preferences").write_text(json.dumps(prefs), encoding="utf-8")


@dataclass
class BridgeEnv:
    home: pathlib.Path
    state: pathlib.Path
    host_dir: pathlib.Path
    socket: pathlib.Path
    endpoint: pathlib.Path


@pytest.fixture(autouse=True)
def bridge_env(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> Iterator[BridgeEnv]:
    home = tmp_path / "home"
    home.mkdir()
    set_home(monkeypatch, home)
    short = pathlib.Path(tempfile.mkdtemp(prefix="ocb", dir=tempfile.gettempdir()))
    env = BridgeEnv(home, tmp_path / "state", tmp_path / "nmh", short / "b.sock", short / "broker.json")
    monkeypatch.setenv("OPTICS_HOME", str(home / ".optics"))
    monkeypatch.setenv("OPTICS_CHROME_BRIDGE_HOME", str(env.state))
    monkeypatch.setenv("OPTICS_CHROME_BRIDGE_HOST_DIR", str(env.host_dir))
    monkeypatch.setenv("OPTICS_CHROME_BRIDGE_SOCKET", str(env.socket))
    if HAS_AF_UNIX:
        monkeypatch.delenv("OPTICS_CHROME_BRIDGE_ENDPOINT", raising=False)
    else:
        monkeypatch.setenv("OPTICS_CHROME_BRIDGE_ENDPOINT", str(env.endpoint))
    monkeypatch.setenv("OPTICS_NON_INTERACTIVE", "1")
    monkeypatch.setenv("LOCALAPPDATA", str(home / "AppData" / "Local"))
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))
    monkeypatch.setenv("COLUMNS", "200")
    for name in ("XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "CHROME_CONFIG_HOME", "OPTICS_CHROME_EXTENSION_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(browsers, "resolve_binary", lambda _candidates: None)
    yield env
    shutil.rmtree(short, ignore_errors=True)


@dataclass
class Launches:
    """What the code under test tried to start outside Python: browsers (argv) and clipboard writes (text)."""

    browsers: list[list[str]] = field(default_factory=list)
    clipboard: list[str] = field(default_factory=list)
    real_popen: Any = REAL_POPEN


class _RecordedProcess:
    def __init__(self, argv: list[str], kwargs: dict[str, Any], launches: Launches, output: str = "") -> None:
        self.args = argv
        self._output = output
        self.pid = 0
        self.returncode = 0
        self.stdin = self.stdout = self.stderr = None
        self._text = bool(kwargs.get("text") or kwargs.get("universal_newlines") or kwargs.get("encoding"))
        self._launches = launches

    def communicate(self, input: Any = None, timeout: float | None = None) -> tuple[Any, Any]:  # noqa: A002
        if input is not None:
            self._launches.clipboard.append(input if isinstance(input, str) else input.decode("utf-8"))
        return (self._output, "") if self._text else (self._output.encode("utf-8"), b"")

    def poll(self) -> int:
        return 0

    def wait(self, timeout: float | None = None) -> int:
        return 0

    def kill(self) -> None:
        self.returncode = 0

    terminate = kill

    def __enter__(self) -> "_RecordedProcess":
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


def _runs_python(program: str) -> bool:
    return os.path.realpath(program) == os.path.realpath(sys.executable) or os.path.basename(program).startswith("python")


@pytest.fixture(autouse=True)
def launches(monkeypatch: pytest.MonkeyPatch) -> Launches:
    """Run Python and read-only tools for real; record every other program (browsers, clipboard tools) instead of starting it.

    The Linux session probe gets a desktop session for its answer, so a launch reaches the browser on a machine with no display."""
    seen = Launches()

    def guarded(args: Any, *rest: Any, **kwargs: Any) -> Any:
        argv = [str(args)] if isinstance(args, (str, bytes, os.PathLike)) else [str(a) for a in args]
        tool = os.path.basename(argv[0]).casefold()
        if _runs_python(argv[0]) or tool in READ_ONLY_TOOLS:
            return REAL_POPEN(args, *rest, **kwargs)
        if tool == SESSION_PROBE:
            return _RecordedProcess(argv, kwargs, seen, output="DISPLAY=:0\n")
        if tool not in CLIPBOARD_TOOLS:
            seen.browsers.append(argv)
        return _RecordedProcess(argv, kwargs, seen)

    monkeypatch.setattr(subprocess, "Popen", guarded)
    return seen


@pytest.fixture(autouse=True)
def no_leaked_bridge_processes(bridge_env: BridgeEnv) -> Iterator[None]:
    """Fail a test that leaves a broker or native host running, and stop what it left."""
    before = bridge_pids()
    yield
    deadline = time.monotonic() + 5.0
    leaked = bridge_pids() - before
    answering = _broker_still_answering()
    while (leaked or answering) and time.monotonic() < deadline:
        time.sleep(0.1)
        leaked = bridge_pids() - before
        answering = _broker_still_answering()
    leaked |= {answering} if answering else set()
    for pid in leaked:
        kill_pid(pid)
    if leaked:
        pytest.fail(f"bridge processes still running 5 s after the test: {sorted(leaked)}")


def _broker_still_answering() -> int | None:
    try:
        pid = BridgeClient(auto_start=False).health(timeout_s=1.0).get("pid")
    except (BridgeError, OSError, ValueError):
        return None
    return pid if isinstance(pid, int) else None


def runs_as(proc: subprocess.Popen, pid: int | None) -> bool:
    """Whether ``pid`` is the Python that ``proc`` started.

    On Windows a venv's python.exe starts the interpreter as a child, so there only a ``proc`` that still runs can be checked."""
    if sys.platform == "win32":
        return pid is not None and proc.poll() is None
    return pid == proc.pid


@dataclass
class BrokerProcess:
    proc: subprocess.Popen
    pid: int


def start_broker(*, argv: list[str] | None = None) -> BrokerProcess:
    """Start a real broker process on the test's address and wait until it answers; ``pid`` is the broker's own."""
    command = argv or [sys.executable, "-m", "optics_framework.engines.drivers.chrome_bridge.broker"]
    proc = REAL_POPEN(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    answered: int | None = None

    def answers() -> bool:
        nonlocal answered
        answered = _broker_still_answering()
        return runs_as(proc, answered)

    wait_until(lambda: answers() or proc.poll() is not None, timeout=10.0, what="the broker to answer")
    return BrokerProcess(proc, answered if answered and runs_as(proc, answered) else proc.pid)


def stop_process(proc: subprocess.Popen, own_pid: int | None = None) -> None:
    """Stop ``proc``, and the Python in it when ``own_pid`` says that it is another process (see ``runs_as``)."""
    if own_pid not in (None, proc.pid):
        kill_pid(own_pid)
    proc.terminate()
    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5.0)


@pytest.fixture
def broker() -> Iterator[BrokerProcess]:
    running = start_broker()
    yield running
    stop_process(running.proc, running.pid)


@pytest.fixture
def client() -> BridgeClient:
    return BridgeClient(auto_start=False)


class FakeError(Exception):
    """Raised by a fake host handler to answer with a coded wire error (contract C2)."""

    def __init__(self, code: str, message: str = "", **data: Any) -> None:
        super().__init__(message or code)
        self.code = code
        self.data = data


class FakeExtensionHost:
    """Stands in for a native host plus extension at the broker's wire boundary."""

    def __init__(
        self,
        instance_id: str | None = None,
        *,
        label: str = "",
        brand: str = "chrome",
        brand_name: str = "Google Chrome",
        profile_email: str = "",
        control_enabled: bool = True,
        handler: Callable[[str, dict[str, Any]], Any] | None = None,
        at_once: bool = False,
    ) -> None:
        self.at_once = at_once  # answers a call while an earlier one still runs, as the extension does
        self.instance_id = instance_id or f"inst-{uuid.uuid4().hex[:12]}"
        self.label = label
        self.brand = brand
        self.brand_name = brand_name
        self.profile_email = profile_email
        self.control_enabled = control_enabled
        self.handler = handler or (lambda method, params: {"echo": method})
        self.received: list[dict[str, Any]] = []
        self.greeting: dict[str, Any] | None = None
        self._greeted = threading.Event()
        self._sock: socket.socket | None = None
        self._send_lock = threading.Lock()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def hello(self) -> dict[str, Any]:
        email = {"profileEmail": self.profile_email} if self.profile_email else {}
        return {
            "type": "hello",
            "role": "extension-host",
            "instanceId": self.instance_id,
            "label": self.label,
            "brand": self.brand,
            "brandName": self.brand_name,
            "browser": self.brand,
            "browserName": self.brand_name,
            "version": protocol.BRIDGE_VERSION,
            "tabsCount": 1,
            "controlEnabled": self.control_enabled,
            **email,
        }

    def send(self, message: dict[str, Any]) -> None:
        data = (json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8")
        with self._send_lock:
            assert self._sock is not None
            self._sock.sendall(data)

    def start(self) -> dict[str, Any] | None:
        """Connect, say hello and return the broker's first reply (``None`` when it closed the connection)."""
        self._sock = protocol.open_broker_socket()
        self._sock.settimeout(None)
        self.send(self.hello())
        self._thread.start()
        self._greeted.wait(timeout=5.0)
        return self.greeting

    def _serve(self) -> None:
        assert self._sock is not None
        reader = self._sock.makefile("rb")
        try:
            for raw in reader:
                self._on_line(raw)
        except (OSError, ValueError):
            pass
        finally:
            self._greeted.set()

    def _on_line(self, raw: bytes) -> None:
        if not raw.strip():
            return
        msg = json.loads(raw)
        if self.greeting is None:
            self.greeting = msg
            self._greeted.set()
        if msg.get("id") and msg.get("method"):
            self.received.append(msg)
            if self.at_once:
                threading.Thread(target=self._reply, args=(msg,), daemon=True).start()
            else:
                self._reply(msg)

    def _reply(self, msg: dict[str, Any]) -> None:
        self.send({"type": "response", "id": msg["id"], **self._answer(msg)})

    def _answer(self, msg: dict[str, Any]) -> dict[str, Any]:
        try:
            return {"result": self.handler(msg["method"], msg.get("params") or {})}
        except FakeError as err:
            return {"error": {"code": err.code, "message": str(err), **err.data}}

    def hang_up(self) -> None:
        """End the connection as a browser that quits does, also while the handler still works on a call."""
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.shutdown(socket.SHUT_RDWR)

    def close(self) -> None:
        self.hang_up()
        if self._sock is not None:
            self._sock.close()
        if self._thread.is_alive():
            self._thread.join(timeout=5.0)

    def __enter__(self) -> "FakeExtensionHost":
        greeting = self.start()
        assert greeting is not None, "the broker closed the connection"
        assert greeting.get("type") == "broker.ack", greeting
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def connected_ids(client: BridgeClient) -> list[str]:
    return [str(c.get("instanceId")) for c in client.connections()]


def default_id(client: BridgeClient) -> str | None:
    return client.health().get("defaultInstanceId")


@pytest.fixture
def fake_chrome(monkeypatch: pytest.MonkeyPatch, bridge_env: BridgeEnv) -> pathlib.Path:
    """Google Chrome installed under the temp home, the only place detection may find a binary; returns its user data folder."""
    binary = chrome_binary(bridge_env.home)
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", f"{binary.parent}{os.pathsep}{os.environ.get('PATH', '')}")
    home = bridge_env.home
    monkeypatch.setattr(browsers, "resolve_binary", lambda candidates: REAL_RESOLVE_BINARY([c for c in candidates if pathlib.Path(c).is_relative_to(home)]))
    user_data = chrome_user_data(bridge_env.home)
    user_data.mkdir(parents=True, exist_ok=True)
    return user_data
