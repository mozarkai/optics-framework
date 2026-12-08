import asyncio
import os
import select
import socket
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from optics_framework.helper import serve_worker


class _AcceptWithContext(asyncio.SelectorEventLoop):
    """``_accept_connection`` with the ``context`` parameter CPython's main branch adds for 3.15."""

    def _accept_connection(self, protocol_factory, sock, sslcontext=None, server=None, backlog=100,  # type: ignore[override]
                           ssl_handshake_timeout=60.0, ssl_shutdown_timeout=30.0, context=None):
        pass


@pytest.mark.parametrize(("asyncio_module", "config", "supported"), [
    (asyncio, serve_worker.Config, True),
    (SimpleNamespace(SelectorEventLoop=type("Loop", (), {})), serve_worker.Config, False),
    (SimpleNamespace(SelectorEventLoop=_AcceptWithContext), serve_worker.Config, False),
    (asyncio, type("Config", (), {}), False),
], ids=["this Python and uvicorn", "asyncio without it", "asyncio with other parameters", "uvicorn before 0.36"])
def test_workers_take_turns_only_while_asyncio_has_the_accept_connection_they_override(monkeypatch, asyncio_module,
                                                                                      config, supported):
    monkeypatch.setattr(serve_worker, "asyncio", asyncio_module)
    monkeypatch.setattr(serve_worker, "Config", config)

    assert serve_worker.locked_accept_supported() is supported


@pytest.mark.skipif(sys.platform != "win32", reason="the accept lock is a Windows mutex")
def test_a_windows_worker_accepts_only_while_it_holds_the_lock_and_a_connection_waits(monkeypatch):
    name = f"optics-test-accept-{os.getpid()}-{time.monotonic_ns()}"
    monkeypatch.setattr(serve_worker, "_accept_lock_name", name)
    loop = serve_worker.LockedAcceptLoop()
    listener = socket.create_server(("127.0.0.1", 0))
    listener.setblocking(False)
    accepted: list[asyncio.BaseTransport] = []

    class _Protocol(asyncio.Protocol):
        def connection_made(self, transport: asyncio.BaseTransport) -> None:  # type: ignore[override]
            accepted.append(transport)
            transport.close()

    async def _accepted() -> None:
        # asyncio hands each connection it accepted to a task, which ends once the protocol has it
        await asyncio.gather(*(task for task in asyncio.all_tasks() if task is not asyncio.current_task()))

    def _turn() -> int:
        loop._accept_connection(_Protocol, listener)
        loop.run_until_complete(_accepted())
        return len(accepted)

    held, done = threading.Event(), threading.Event()

    def _other_worker() -> None:
        other = serve_worker._NamedMutex(name)
        assert other.acquire()
        held.set()
        done.wait(10)
        other.release()

    clients: list[socket.socket] = []
    worker = threading.Thread(target=_other_worker)
    try:
        started = time.monotonic()
        assert _turn() == 0  # no connection waits: the turn ends at once
        assert time.monotonic() - started < 2

        clients.append(socket.create_connection(listener.getsockname()))
        worker.start()
        assert held.wait(10)
        assert _turn() == 0  # another worker holds the lock: this one leaves the connection to it
        assert select.select([listener], [], [], 0)[0] == [listener]

        done.set()
        worker.join(10)
        assert _turn() == 1

        clients.append(socket.create_connection(listener.getsockname()))
        clients.append(socket.create_connection(listener.getsockname()))
        assert _turn() == 3  # a turn takes every connection that waits, as asyncio's own does
    finally:
        done.set()
        for client in clients:
            client.close()
        listener.close()
        loop.close()
