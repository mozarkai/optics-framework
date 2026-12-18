"""Serialize Windows workers' calls to accept() on the one listening socket they share.

Windows' select() wakes every worker when a connection arrives, and a worker that loses the race can wait in accept()
on the shared socket although it is non-blocking, stopping its event loop meanwhile. A mutex named with a random
part the supervisor hands to its workers lets one worker call accept() at a time. A helper thread takes the mutex,
accepts one connection and hands it to the event loop through a private socketpair, waiting while the event loop has
not taken it yet, so a busy or paused mutex holder never blocks the event loop and a delayed event loop leaves new
connections in the kernel backlog; a timeout is retried later instead of spinning in the loop.
"""
from __future__ import annotations

import ctypes
import select
import secrets
import socket
import sys
import threading
from collections import deque
from typing import Any, Optional

_NAME_PREFIX = "Local\\optics-serve-accept-"
_MUTEX_MODIFY_STATE = 0x0001
_SYNCHRONIZE = 0x00100000
_WAIT_OBJECT_0 = 0x00000000
_WAIT_ABANDONED = 0x00000080
_WAIT_TIMEOUT = 0x00000102

_LOCK_WAIT_S = 0.05
_RETRY_DELAY_S = 0.01
_HANDOFF_CAPACITY = 1

_kernel32: Any = None


def _win32() -> Any:
    global _kernel32
    if _kernel32 is not None:
        return _kernel32
    if sys.platform != "win32":
        raise OSError("the Windows accept mutex is only available on Windows")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.OpenMutexW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
    kernel32.OpenMutexW.restype = ctypes.c_void_p
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.WaitForSingleObject.restype = ctypes.c_uint32
    kernel32.ReleaseMutex.argtypes = [ctypes.c_void_p]
    kernel32.ReleaseMutex.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    _kernel32 = kernel32
    return kernel32


def _win_error() -> OSError:
    return ctypes.WinError(ctypes.get_last_error())


class AcceptMutex:
    """A Windows mutex shared by the supervisor and its workers, owned only while one worker calls accept()."""

    def __init__(self, handle: int, name: str) -> None:
        self._handle: Optional[int] = handle
        self.name = name

    @classmethod
    def create(cls) -> "AcceptMutex":
        name = f"{_NAME_PREFIX}{secrets.token_hex(16)}"
        handle = _win32().CreateMutexW(None, False, name)
        if not handle:
            raise _win_error()
        return cls(handle, name)

    @classmethod
    def open(cls, name: str) -> "AcceptMutex":
        handle = _win32().OpenMutexW(_MUTEX_MODIFY_STATE | _SYNCHRONIZE, False, name)
        if not handle:
            raise _win_error()
        return cls(handle, name)

    def acquire(self, timeout_s: float = _LOCK_WAIT_S) -> bool:
        handle = self._require_open()
        timeout_ms = max(0, min(round(timeout_s * 1000), 0xFFFFFFFE))
        result = _win32().WaitForSingleObject(handle, timeout_ms)
        if result == _WAIT_TIMEOUT:
            return False
        # A killed worker that held the mutex leaves it abandoned; Windows still hands us ownership, to release later.
        if result not in (_WAIT_OBJECT_0, _WAIT_ABANDONED):
            raise _win_error()
        return True

    def release(self) -> None:
        handle = self._require_open()
        if not _win32().ReleaseMutex(handle):
            raise _win_error()

    def close(self) -> None:
        handle, self._handle = self._handle, None
        if handle:
            _win32().CloseHandle(handle)

    def _require_open(self) -> int:
        if self._handle is None:
            raise ValueError("the accept mutex is closed")
        return self._handle


class LockedAcceptSocket:
    """A listening socket proxy that accepts on a helper thread under the shared mutex and wakes the event loop."""

    def __init__(self, sock: Any, mutex: Any) -> None:
        self._sock = sock
        self._mutex = mutex
        self._gate, self._wake = socket.socketpair()
        self._gate.setblocking(False)
        self._wake.setblocking(False)
        self._state = threading.Condition()
        self._results: deque[tuple[bool, Any]] = deque()
        self._stopping = threading.Event()
        self._closed = False
        try:
            sock.setblocking(False)
        except Exception:
            self._gate.close()
            self._wake.close()
            raise
        self._thread = threading.Thread(target=self._accept_loop, name="optics-accept", daemon=True)
        self._thread.start()

    def fileno(self) -> int:
        return self._gate.fileno()

    def accept(self) -> Any:
        with self._state:
            if not self._results:
                self._drain_gate()
                raise BlockingIOError
            ok, value = self._results.popleft()
            self._drain_gate()
            self._state.notify_all()
        if not ok:
            raise value
        return value

    def close(self) -> None:
        self._stopping.set()
        with self._state:
            if self._closed:
                return
            self._closed = True
            self._state.notify_all()
            try:
                self._gate.send(b"\0")  # wakes the helper thread if it is waiting for socket readiness
            except OSError:
                pass
        self._thread.join()
        with self._state:
            results = list(self._results)
            self._results.clear()
        for ok, value in results:
            if ok:
                value[0].close()
        self._sock.close()
        self._gate.close()
        self._wake.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._sock, name)

    def _accept_loop(self) -> None:
        while self._wait_for_space() and self._wait_for_listener():
            acquired = self._acquire()
            if acquired is None:
                return
            if not acquired:
                self._stopping.wait(_RETRY_DELAY_S)
                continue
            if not self._accept_under_mutex():
                return

    def _wait_for_space(self) -> bool:
        with self._state:
            while not self._stopping.is_set() and len(self._results) >= _HANDOFF_CAPACITY:
                self._state.wait()
            return not self._stopping.is_set()

    def _wait_for_listener(self) -> bool:
        try:
            readable, _, _ = select.select([self._sock, self._wake], [], [])
        except (OSError, ValueError):
            return False
        if self._stopping.is_set() or self._wake in readable:
            return False
        return self._sock in readable

    def _acquire(self) -> Optional[bool]:
        try:
            return self._mutex.acquire(_LOCK_WAIT_S)
        except (OSError, ValueError) as exc:
            if not self._stopping.is_set():
                self._post(False, exc)
            return None

    def _accept_under_mutex(self) -> bool:
        ok = False
        value: Any = None
        try:
            value = self._sock.accept()
            ok = True
        except (BlockingIOError, InterruptedError):
            pass
        except OSError as exc:
            if not self._stopping.is_set():
                value = exc
        try:
            self._mutex.release()
        except (OSError, ValueError) as exc:
            if ok:
                value[0].close()
            if not self._stopping.is_set():
                self._post(False, exc)
            return False
        if ok or value is not None:
            self._post(ok, value)
        return True

    def _post(self, ok: bool, value: Any) -> None:
        with self._state:
            if self._closed:
                if ok:
                    value[0].close()
                return
            self._results.append((ok, value))
            try:
                self._wake.send(b"\0")
            except OSError:
                pass

    def _drain_gate(self) -> None:
        while True:
            try:
                if not self._gate.recv(4096):
                    return
            except OSError:
                return
