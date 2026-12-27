"""Chrome Native Messaging host that relays between one browser profile and the broker."""

from __future__ import annotations

import json
import os
import queue
import socket
import sys
import threading
from typing import Any, BinaryIO

from optics_framework.common.processes import pid_alive
from optics_framework.engines.drivers.chrome_bridge.browsers import detect_parent_browser, parent_command
from optics_framework.engines.drivers.chrome_bridge.protocol import (
    MessageTooLargeError,
    encode_line,
    launcher_path,
    open_broker_socket,
    read_native_message,
    spawn_broker_detached,
    write_native_message,
)

PARENT_CHECK_S = 2.0


def _too_large(message_id: str, exc: MessageTooLargeError) -> dict[str, Any]:
    return {"type": "response", "id": message_id, "error": {"code": "message_too_large", "message": str(exc)}}


class NativeHostBridge:
    """Relays Chrome's stdio to the broker until Chrome closes stdin or the parent process is gone."""

    def __init__(self, *, parent_pid: int, stdin: BinaryIO, stdout: BinaryIO) -> None:
        self._parent_pid = parent_pid
        self._stdin = stdin
        self._stdout = stdout
        self._stop = threading.Event()
        self._hello: dict[str, Any] = {}
        self._hello_ready = threading.Event()
        self._to_broker: queue.Queue[dict[str, Any]] = queue.Queue()
        self._sock: socket.socket | None = None
        self._sock_lock = threading.Lock()

    def close(self) -> None:
        """Stop relaying; shutting the broker socket down wakes the thread blocked reading it."""
        self._stop.set()
        with self._sock_lock:
            sock = self._sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                return

    def _enrich_hello(self, msg: dict[str, Any]) -> dict[str, Any]:
        # The extension knows the product but not the channel, so a parent process that is a known browser names it.
        browser, browser_name = detect_parent_browser(parent_command(self._parent_pid))
        brand = msg.get("brand")
        if browser == "chromium" and isinstance(brand, str) and brand:
            browser, browser_name = brand, str(msg.get("brandName") or brand)
        hello = {
            "type": "hello",
            "role": "extension-host",
            "instanceId": msg.get("instanceId"),
            "label": msg.get("label") or "",
            "browser": browser,
            "browserName": browser_name,
            "version": msg.get("version") or "",
            "tabsCount": msg.get("tabsCount") or 0,
            "controlEnabled": msg.get("controlEnabled") is not False,
            "browserPid": self._parent_pid,
        }
        if msg.get("profileEmail"):
            hello["profileEmail"] = msg["profileEmail"]
        return hello

    def _update_profile(self, msg: dict[str, Any]) -> None:
        updated = dict(self._hello)
        if "label" in msg:
            updated["label"] = msg.get("label") or ""
        if "controlEnabled" in msg:
            updated["controlEnabled"] = msg.get("controlEnabled") is not False
        self._hello = updated
        self._to_broker.put(msg)

    def _from_chrome(self, msg: dict[str, Any]) -> None:
        mtype = msg.get("type")
        if mtype == "hello":
            self._hello = self._enrich_hello(msg)
            if self._hello_ready.is_set():
                self._to_broker.put(self._hello)
            self._hello_ready.set()
        elif mtype == "profile.update":
            self._update_profile(msg)
        elif mtype == "profile.makeDefault":
            self._to_broker.put(msg)
        elif "id" in msg:
            reply = {key: msg[key] for key in ("result", "error") if msg.get(key) is not None}
            self._to_broker.put({"type": "response", "id": msg["id"], **reply})

    def _read_chrome(self) -> None:
        try:
            while True:
                try:
                    msg = read_native_message(self._stdin)
                except MessageTooLargeError as exc:
                    if exc.message_id:
                        self._to_broker.put(_too_large(exc.message_id, exc))
                    continue
                if msg is None:
                    return
                self._from_chrome(msg)
        except (EOFError, OSError, ValueError):
            return
        finally:
            self.close()

    def _watch_parent(self) -> None:
        while not self._stop.wait(PARENT_CHECK_S):
            if os.getppid() != self._parent_pid or not pid_alive(self._parent_pid):
                self.close()

    def _relay_to_chrome(self, raw: bytes) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        try:
            write_native_message(self._stdout, msg)
        except OSError:
            self.close()

    def _write_broker(self, sock: socket.socket, done: threading.Event) -> None:
        while not done.is_set():
            try:
                item = self._to_broker.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                sock.sendall(encode_line(item))
            except OSError:
                return

    def _pump(self, sock: socket.socket) -> None:
        with self._sock_lock:
            self._sock = sock
        done = threading.Event()
        writer = threading.Thread(target=self._write_broker, args=(sock, done), daemon=True)
        try:
            if self._stop.is_set():
                return
            sock.sendall(encode_line(self._hello))
            writer.start()
            for raw in sock.makefile("rb"):
                self._relay_to_chrome(raw)
        except OSError:
            return
        finally:
            done.set()
            with self._sock_lock:
                self._sock = None
            sock.close()

    def run(self) -> None:
        """Wait for the extension's hello, then stay connected to the broker, starting it when it is down; exit once uninstalled."""
        threading.Thread(target=self._read_chrome, daemon=True).start()
        threading.Thread(target=self._watch_parent, daemon=True).start()
        while not self._stop.is_set() and not self._hello_ready.wait(0.1):
            continue
        failures = 0
        while not self._stop.is_set():
            try:
                sock = open_broker_socket()
            except OSError:
                if not launcher_path().is_file():
                    return
                if failures == 0:
                    spawn_broker_detached()
                failures += 1
                self._stop.wait(min(1.5, 0.1 * failures))
                continue
            failures = 0
            self._pump(sock)
            self._stop.wait(0.1)


def main() -> None:
    NativeHostBridge(parent_pid=os.getppid(), stdin=sys.stdin.buffer, stdout=sys.stdout.buffer).run()
    # After the parent died the stdin thread is still blocked in read(), and a normal shutdown would abort on its lock.
    os._exit(0)


if __name__ == "__main__":
    main()
