"""The native host as Chrome starts it: a real process speaking Chrome's framing on stdin and stdout."""
from __future__ import annotations

import contextlib
import io
import queue
import subprocess  # nosec B404
import sys
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from optics_framework.engines.drivers.chrome_bridge import protocol
from optics_framework.engines.drivers.chrome_bridge.client import BridgeError

from .conftest import REAL_POPEN, connected_ids, wait_until

HOST_ARGV = [sys.executable, "-m", "optics_framework.engines.drivers.chrome_bridge.native_host"]


class ChromeSide:
    """The browser's end of the native messaging pipes."""

    def __init__(self, proc: subprocess.Popen) -> None:
        self.proc = proc
        self.messages: queue.Queue[dict[str, Any] | None] = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        try:
            while (message := protocol.read_native_message(self.proc.stdout)) is not None:
                self.messages.put(message)
        except (EOFError, OSError, ValueError):
            pass
        self.messages.put(None)

    def send(self, message: dict[str, Any]) -> None:
        protocol.write_native_message(self.proc.stdin, message)

    def hello(self, instance_id: str, **extra: Any) -> None:
        self.send({"type": "hello", "instanceId": instance_id, "label": "", "version": protocol.BRIDGE_VERSION, "tabsCount": 1, **extra})

    def next_request(self, timeout: float = 10.0) -> dict[str, Any]:
        while True:
            message = self.messages.get(timeout=timeout)
            assert message is not None, "the native host closed its stdout"
            if message.get("method"):
                return message


@contextlib.contextmanager
def native_host() -> Iterator[ChromeSide]:
    proc = REAL_POPEN(HOST_ARGV, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        yield ChromeSide(proc)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5.0)
        for pipe in (proc.stdin, proc.stdout):
            with contextlib.suppress(OSError):
                pipe.close()


def test_native_host_exits_on_stdin_eof(broker, client):
    with native_host() as chrome:
        chrome.hello("host-eof-0001")
        wait_until(lambda: "host-eof-0001" in connected_ids(client), what="the host to register")
        chrome.proc.stdin.close()
        try:
            chrome.proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pytest.fail("the native host kept running 2 s after Chrome closed its stdin")
        wait_until(lambda: not client.connections(), timeout=2.0, what="the broker to drop the connection")


def test_native_host_keeps_the_browser_the_extension_reports(broker, client):
    with native_host() as chrome:
        chrome.hello(
            "host-brand-0001",
            brand="msedge",
            brandName="Microsoft Edge",
            activeTab={"id": 3, "title": "Bank statement", "url": "https://bank.test/"},
        )
        conn = wait_until(
            lambda: next((c for c in client.connections() if c["instanceId"] == "host-brand-0001"), None),
            what="the host to register",
        )
        assert (conn["browser"], conn["browserName"]) == ("msedge", "Microsoft Edge")
        assert "Bank statement" not in str(client.health())


def test_native_host_refuses_messages_chrome_cannot_take(broker, client):
    with native_host() as chrome:
        chrome.hello("host-size-0001")
        wait_until(lambda: "host-size-0001" in connected_ids(client), what="the host to register")
        with pytest.raises(BridgeError, match="too large") as too_large:
            client.request("page.type", {"text": "x" * 2_000_000}, timeout_s=20)
        assert too_large.value.code == "message_too_large"
        reply: dict[str, Any] = {}
        answer = threading.Thread(target=lambda: reply.update(client.request("tabs.list", {}, timeout_s=10)))
        answer.start()
        request = chrome.next_request()
        assert request["method"] == "tabs.list"
        chrome.send({"id": request["id"], "result": {"tabs": []}})
        answer.join(timeout=10.0)
        assert reply == {"tabs": []}


def test_extension_id_is_the_one_users_load():
    assert protocol.extension_id() == "gjngnnofmdjekhjjhcigakhhemlineim"


@pytest.mark.parametrize(("frame", "error", "match"), [
    (b"\x01\x00", EOFError, "length header"),
    (b"\x00\x00\x00\x00", ValueError, "length: 0"),
    (b"\x0a\x00\x00\x00{}", EOFError, "payload"),
    (b"\x03\x00\x00\x00[1]", ValueError, "JSON object"),
])
def test_native_framing_rejects_frames_chrome_never_sends(frame, error, match):
    stream = io.BytesIO(frame)
    with pytest.raises(error, match=match):
        protocol.read_native_message(stream)


def test_native_frame_over_the_limit_is_answered_by_id_and_skipped():
    size = protocol.MAX_MESSAGE_BYTES + 1
    head = b'{"id":"big-1","result":"'
    stream = io.BytesIO(size.to_bytes(4, "little") + head + bytes(size - len(head)) + b"\x02\x00\x00\x00{}")
    with pytest.raises(protocol.MessageTooLargeError, match="too large") as too_large:
        protocol.read_native_message(stream)
    assert too_large.value.message_id == "big-1"
    assert protocol.read_native_message(stream) == {}
