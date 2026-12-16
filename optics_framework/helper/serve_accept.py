"""Serialize Windows workers' calls to accept() on the one listening socket they share.

Windows' select() wakes every worker when a connection arrives, and a worker that loses the race can wait in accept()
on the shared socket although it is non-blocking, stopping its event loop meanwhile. A mutex named with a random
part the supervisor hands to its workers lets one worker call accept() at a time.
"""
from __future__ import annotations

import ctypes
import secrets
import sys
from typing import Any, Optional

_NAME_PREFIX = "Local\\optics-serve-accept-"
_MUTEX_MODIFY_STATE = 0x0001
_SYNCHRONIZE = 0x00100000
_INFINITE = 0xFFFFFFFF
_WAIT_OBJECT_0 = 0x00000000
_WAIT_ABANDONED = 0x00000080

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

    def acquire(self) -> None:
        handle = self._require_open()
        result = _win32().WaitForSingleObject(handle, _INFINITE)
        # A killed worker that held the mutex leaves it abandoned; Windows still hands us ownership, to release later.
        if result not in (_WAIT_OBJECT_0, _WAIT_ABANDONED):
            raise _win_error()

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
    """A listening socket proxy whose accept() takes the shared mutex, so Windows workers do not race in accept()."""

    def __init__(self, sock: Any, mutex: AcceptMutex) -> None:
        self._sock = sock
        self._mutex = mutex

    def accept(self) -> Any:
        self._mutex.acquire()
        try:
            return self._sock.accept()
        finally:
            self._mutex.release()

    def close(self) -> None:
        self._sock.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._sock, name)
