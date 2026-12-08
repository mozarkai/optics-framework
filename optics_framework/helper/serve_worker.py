"""One worker of ``optics serve --workers``, in a module of its own that imports nothing more than uvicorn.

uvicorn's supervisor pings each worker from half a second after it starts and replaces one that has not answered
within 5 s, and a spawned worker answers only once it has imported the module of its target. ``helper.serve`` takes
seconds to import, so a worker could be replaced before it had started.
"""
import asyncio
import inspect
import select
import socket
from typing import Any, Optional

from uvicorn import Config

# The import string by which uvicorn's ``loop`` setting names ``LockedAcceptLoop`` as a worker's loop factory.
LOCKED_ACCEPT_LOOP = f"{__name__}:LockedAcceptLoop"

# ``_accept_connection`` as asyncio has it from Python 3.11 to 3.14; ``LockedAcceptLoop`` overrides it.
_ACCEPT_CONNECTION_PARAMS = ("self", "protocol_factory", "sock", "sslcontext", "server", "backlog",
                             "ssl_handshake_timeout", "ssl_shutdown_timeout")

_accept_lock_name: Optional[str] = None


def serve(config: Config, timeout_s: float, accept_lock_name: Optional[str] = None,
          sockets: Optional[list[socket.socket]] = None) -> None:
    """Serve the API in this worker: its lifespan sets its session limit, and the SIGTERM the supervisor passes on
    drains its sessions for up to ``timeout_s``. With ``accept_lock_name``, a ``LockedAcceptLoop`` takes the workers'
    accept lock of that name."""
    from optics_framework.common import expose_api
    from optics_framework.common.server_ops import DrainingServer

    global _accept_lock_name
    _accept_lock_name = accept_lock_name
    DrainingServer(config, expose_api.server_state, timeout_s).run(sockets=sockets)


def locked_accept_supported() -> bool:
    """Whether a Windows worker can run on ``LockedAcceptLoop``: uvicorn takes a loop factory, and asyncio's
    ``_accept_connection``, a private method, has the parameters the loop overrides."""
    method = getattr(asyncio.SelectorEventLoop, "_accept_connection", None)
    if method is None or not hasattr(Config, "get_loop_factory"):
        return False
    try:
        return tuple(inspect.signature(method).parameters) == _ACCEPT_CONNECTION_PARAMS
    except (TypeError, ValueError):
        return False


class _NamedMutex:
    """A Windows mutex the workers share by name. One whose holder died is taken as abandoned, so it never sticks."""

    _TAKEN = (0x0, 0x80)  # WAIT_OBJECT_0, WAIT_ABANDONED

    def __init__(self, name: str) -> None:
        import ctypes
        from ctypes import wintypes

        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        self._kernel32.CreateMutexW.restype = wintypes.HANDLE
        self._kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        self._kernel32.WaitForSingleObject.restype = wintypes.DWORD
        self._kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self._kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
        self._handle = self._kernel32.CreateMutexW(None, False, name)
        if not self._handle:
            raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]

    def acquire(self) -> bool:
        """Take the mutex if no other worker holds it, without waiting."""
        return self._kernel32.WaitForSingleObject(self._handle, 0) in self._TAKEN

    def release(self) -> None:
        self._kernel32.ReleaseMutex(self._handle)


class LockedAcceptLoop(asyncio.SelectorEventLoop):
    """A Windows worker's loop, which accepts from the socket the workers share only while it holds their accept lock,
    and only a connection that still waits there.

    A connection wakes every worker's select(). On Windows, the worker that lost it then waited in accept() until the
    next connection came, although the socket does not block, and its kept-alive connections got no reply meanwhile
    (#2013). A worker that finds the lock taken skips its turn: the socket stays readable while a connection waits, so
    select() wakes it again.
    """

    def __init__(self) -> None:
        super().__init__()
        self._accept_lock = _NamedMutex(_accept_lock_name) if _accept_lock_name else None

    def _accept_connection(self, protocol_factory: Any, sock: socket.socket, *args: Any) -> None:
        lock = self._accept_lock
        if lock is None:
            super()._accept_connection(protocol_factory, sock, *args)
            return
        if not lock.acquire():
            return
        try:
            if select.select([sock], [], [], 0)[0]:
                super()._accept_connection(protocol_factory, sock, *args)
        finally:
            lock.release()
