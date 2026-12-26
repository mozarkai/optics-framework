"""The broker and its client over a real socket: message sizes, lifecycle, singleton, routing and authentication."""
from __future__ import annotations

import json
import socket
import subprocess  # nosec B404
import sys
import threading
import time
from contextlib import ExitStack

import pytest

from optics_framework.engines.drivers.chrome_bridge import native_host, protocol
from optics_framework.engines.drivers.chrome_bridge.client import BridgeClient, BridgeError

from .conftest import (
    HAS_AF_UNIX,
    REAL_POPEN,
    BridgeEnv,
    FakeExtensionHost,
    connected_ids,
    default_id,
    kill_pid,
    pid_alive,
    runs_as,
    start_broker,
    stop_process,
    wait_until,
)

BROKER_ARGV = [sys.executable, "-m", "optics_framework.engines.drivers.chrome_bridge.broker"]
OLD_BROKER_ARGV = [
    sys.executable,
    "-c",
    "import optics_framework.engines.drivers.chrome_bridge.protocol as p; p.BRIDGE_VERSION = '0.0.0-old'; "
    "from optics_framework.engines.drivers.chrome_bridge import broker; broker.main()",
]


def error_code(message: dict | None) -> object:
    error = (message or {}).get("error")
    return error.get("code") if isinstance(error, dict) else error


def exits_within(proc: subprocess.Popen, seconds: float) -> bool:
    try:
        proc.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        return False
    return True


def broker_address(env: BridgeEnv):
    return env.socket if HAS_AF_UNIX else env.endpoint


def test_broker_relays_large_messages(broker, client):
    def handler(method, params):
        if method == "page.source":
            return {"html": "x" * 1_000_000}
        return {"length": len(params.get("text", ""))}

    with FakeExtensionHost(label="Work", handler=handler) as host:
        assert len(client.request("page.source", {}, timeout_s=20)["html"]) == 1_000_000
        assert client.request("page.type", {"text": "y" * 200_000}, timeout_s=20) == {"length": 200_000}
        for size in (20_000_000, protocol.MAX_MESSAGE_BYTES + 1):
            with pytest.raises(BridgeError, match="too large") as too_large:
                client.request("page.type", {"text": "z" * size}, timeout_s=20)
            assert too_large.value.code == "message_too_large"
            assert client.request("page.type", {"text": "ok"}) == {"length": 2}
        assert connected_ids(client) == [host.instance_id]


@pytest.mark.parametrize("stop", [
    pytest.param("sigterm", marks=pytest.mark.skipif(sys.platform == "win32", reason="terminate() is TerminateProcess on Windows, so no handler can run")),
    "uninstall",
])
def test_broker_stops_with_a_host_connected(cli, bridge_env, stop):
    running = start_broker()
    try:
        with FakeExtensionHost(label="Work"):
            if stop == "sigterm":
                running.proc.terminate()
            else:
                result = cli("chrome", "uninstall")
                assert result.returncode == 0, result.stderr
                assert f"Stopped broker (pid {running.pid})" in result.stdout
            assert exits_within(running.proc, 3.0), "the broker kept running 3 s after it was told to stop"
        assert not broker_address(bridge_env).exists()
    finally:
        stop_process(running.proc, running.pid)


def test_concurrent_broker_starts_leave_one(bridge_env, client):
    if HAS_AF_UNIX:
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(str(bridge_env.socket))
        stale.close()
    procs = [REAL_POPEN(BROKER_ARGV, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for _ in range(5)]
    try:
        deadline = time.monotonic() + 5.0
        alive = [p for p in procs if p.poll() is None]
        while len(alive) > 1 and time.monotonic() < deadline:
            time.sleep(0.05)
            alive = [p for p in procs if p.poll() is None]
        assert len(alive) == 1, f"{len(alive)} brokers kept running"
        assert runs_as(alive[0], client.health()["pid"])
    finally:
        for proc in procs:
            stop_process(proc)


def test_broker_spawn_ignores_project_modules(tmp_path, monkeypatch, client):
    project = tmp_path / "project"
    project.mkdir()
    marker = tmp_path / "imported-project-secrets"
    (project / "secrets.py").write_text(
        f"import pathlib\npathlib.Path({str(marker)!r}).write_text('imported')\n"
        "from random import randbytes\n\n\ndef token_hex(n=32):\n    return randbytes(n).hex()\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(project)
    native_host.spawn_broker_detached()
    pid = wait_until(lambda: _answering_pid(client), timeout=10.0, what="the spawned broker")
    try:
        assert not marker.exists(), "the broker imported secrets.py from the caller's working folder"
    finally:
        kill_pid(pid)
        wait_until(lambda: not pid_alive(pid), what="the spawned broker to stop")


def _answering_pid(client: BridgeClient) -> int | None:
    try:
        return client.health(timeout_s=1.0)["pid"]
    except BridgeError:
        return None


def test_before_send_runs_again_when_the_target_reconnects(broker, client):
    host = FakeExtensionHost()
    attempts = 0
    with ExitStack() as stack:
        def before_send():
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                stack.enter_context(host)

        result = client.request("page.click", target=host.instance_id, reconnect_timeout_s=3, before_send=before_send)
        assert result == {"echo": "page.click"}
        assert attempts == 2
        assert len(host.received) == 1


def test_default_survives_reconnect(broker, client, cli):
    with FakeExtensionHost(label="Personal") as personal, FakeExtensionHost(label="Work") as work:
        chosen = cli("chrome", "default", personal.instance_id)
        assert chosen.returncode == 0, chosen.stdout
        assert default_id(client) == personal.instance_id
        work.close()
        wait_until(lambda: work.instance_id not in connected_ids(client), what="Work to disconnect")
        with FakeExtensionHost(work.instance_id, label="Work"):
            assert default_id(client) == personal.instance_id


@pytest.mark.parametrize("transport", ["unix", "tcp"])
@pytest.mark.parametrize(("selector", "chosen"), [
    ("abcdef12-personal", "abcdef12-personal"),
    ("abcdef12", "abcdef12-personal"),
    ("abcdef34", "abcdef34-work"),
])
def test_instance_id_or_prefix_selects_a_profile(monkeypatch, bridge_env, cli, transport, selector, chosen):
    if transport == "unix" and not HAS_AF_UNIX:
        pytest.skip("this platform has no AF_UNIX")
    if transport == "tcp":
        monkeypatch.setenv("OPTICS_CHROME_BRIDGE_ENDPOINT", str(bridge_env.endpoint))
    running = start_broker()
    client = BridgeClient(auto_start=False)
    try:
        with FakeExtensionHost("abcdef12-personal", label="Personal") as personal, FakeExtensionHost("abcdef34-work", label="Work") as work:
            hosts = {personal.instance_id: personal, work.instance_id: work}
            result = cli("chrome", "default", selector)
            assert result.returncode == 0, result.stdout
            assert default_id(client) == chosen
            client.request("tabs.list", target=selector)
            assert hosts[chosen].received[-1]["method"] == "tabs.list"
            with pytest.raises(BridgeError, match="abcdef12-personal") as ambiguous:
                client.request("tabs.list", target="abcdef")
            assert ambiguous.value.code == "ambiguous_target"
    finally:
        stop_process(running.proc, running.pid)


def test_popup_default_and_fallback_on_disconnect(broker, client):
    with FakeExtensionHost(label="Personal") as personal:
        with FakeExtensionHost(label="Work") as work:
            personal.send({"type": "profile.makeDefault", "instanceId": personal.instance_id})
            wait_until(lambda: default_id(client) == personal.instance_id, what="the popup's default")
            client.request("tabs.list")
            assert personal.received[-1]["method"] == "tabs.list"
            assert work.received == []
            personal.close()
            wait_until(lambda: default_id(client) == work.instance_id, what="the default to fall back to Work")


def test_duplicate_instance_refused(broker, client):
    with FakeExtensionHost("same-instance-0001", label="First") as first:
        impostor = FakeExtensionHost(first.instance_id, label="Impostor")
        try:
            greeting = impostor.start()
            assert error_code(greeting) == "duplicate_instance", greeting
        finally:
            impostor.close()
        assert [c["label"] for c in client.connections()] == ["First"]
        assert default_id(client) == first.instance_id


def test_mismatched_broker_is_replaced():
    old = start_broker(argv=OLD_BROKER_ARGV)
    replacement = None
    try:
        replacement = BridgeClient(auto_start=True).health()["pid"]
        assert replacement != old.pid, "the client kept using a broker of another version"
        assert exits_within(old.proc, 5.0), "the old broker kept running"
    finally:
        stop_process(old.proc, old.pid)
        if replacement and replacement != old.pid:
            kill_pid(replacement)
            wait_until(lambda: not pid_alive(replacement), what="the replacement broker to stop")


def _read_until_closed(sock: socket.socket, seconds: float) -> bytes | None:
    """Everything the peer sent before closing, or ``None`` when it kept the connection open."""
    sock.settimeout(seconds)
    received = b""
    try:
        while chunk := sock.recv(65536):
            received += chunk
    except TimeoutError:
        return None
    return received


@pytest.mark.parametrize("lines", [
    pytest.param([b"not-json\n"], id="not-json"),
    pytest.param([b'{"type": "request", "id": "1", "method": "bridge.health"}\n'], id="request-before-handshake"),
    pytest.param([b'{"type": "auth", "nonce": "n1"}\n', b'{"type": "auth", "proof": "' + b"0" * 64 + b'"}\n'], id="wrong-proof"),
])
def test_tcp_broker_closes_unauthenticated_connections(monkeypatch, bridge_env, lines):
    monkeypatch.setenv("OPTICS_CHROME_BRIDGE_ENDPOINT", str(bridge_env.endpoint))
    running = start_broker()
    try:
        port = json.loads(bridge_env.endpoint.read_text(encoding="utf-8"))["port"]
        with socket.create_connection(("127.0.0.1", int(port)), timeout=2.0) as raw:
            raw.sendall(b"".join(lines))
            received = _read_until_closed(raw, 2.0)
        assert received is not None, "the broker kept an unauthenticated connection open"
        assert b'"result"' not in received
        assert b'"ok":true' not in received.replace(b" ", b"")
    finally:
        stop_process(running.proc, running.pid)


def test_client_refuses_an_unverified_tcp_broker(monkeypatch, bridge_env):
    monkeypatch.setenv("OPTICS_CHROME_BRIDGE_ENDPOINT", str(bridge_env.endpoint))
    squatter = socket.create_server(("127.0.0.1", 0))
    port = squatter.getsockname()[1]
    bridge_env.endpoint.write_text(json.dumps({"port": port, "token": "t" * 64}), encoding="utf-8")
    received: list[bytes] = []

    def listen() -> None:
        conn, _ = squatter.accept()
        conn.settimeout(3.0)
        try:
            while chunk := conn.recv(65536):
                received.append(chunk)
        except TimeoutError:
            pass
        finally:
            conn.close()

    thread = threading.Thread(target=listen, daemon=True)
    thread.start()
    try:
        client = BridgeClient(auto_start=False)
        with pytest.raises(BridgeError):
            client.request("page.type", {"text": "hunter2"}, timeout_s=1.0)
    finally:
        thread.join(timeout=5.0)
        squatter.close()
    assert b"hunter2" not in b"".join(received), "the client sent a typed value to an unverified listener"
    assert not bridge_env.endpoint.exists()
