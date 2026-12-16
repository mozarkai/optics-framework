"""The shared accept mutex proxy for Windows workers (``optics_framework/helper/serve_accept.py``)."""
import asyncio
import contextlib
import socket
import threading
import time

import pytest

from optics_framework.helper import serve_accept
from optics_framework.helper.serve_accept import AcceptMutex, LockedAcceptSocket


@contextlib.contextmanager
def _listening():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    try:
        yield listener
    finally:
        listener.close()


def _poll_accept(sock):
    deadline = time.monotonic() + 5
    while True:
        try:
            return sock.accept()
        except BlockingIOError:
            assert time.monotonic() < deadline, "no connection was accepted"
            time.sleep(0.005)


class _ImmediateMutex:
    def __init__(self):
        self.events: list[object] = []

    def acquire(self, timeout_s):
        self.events.append(("acquire", timeout_s))
        return True

    def release(self):
        self.events.append("release")


def test_accept_hands_over_a_connection_and_forwards_socket_operations():
    with _listening() as listener:
        mutex = _ImmediateMutex()
        sock = LockedAcceptSocket(listener, mutex)
        try:
            address = listener.getsockname()
            assert (sock.family, sock.type, sock.getsockname()) == (socket.AF_INET, socket.SOCK_STREAM, address)
            assert sock.fileno() != listener.fileno()
            client = socket.create_connection(address, timeout=5)
            try:
                conn, peer = _poll_accept(sock)
                try:
                    assert peer[0] == "127.0.0.1"
                    client.sendall(b"hi")
                    assert conn.recv(2) == b"hi"
                finally:
                    conn.close()
            finally:
                client.close()
            with pytest.raises(BlockingIOError):
                sock.accept()
            assert [event[0] if isinstance(event, tuple) else event for event in mutex.events[:2]] == [
                "acquire", "release"]
            acquired = mutex.events[0]
            assert isinstance(acquired, tuple)
            assert 0 < acquired[1] <= 0.1
        finally:
            sock.close()
        assert listener.fileno() == -1


def test_accept_releases_the_mutex_when_no_connection_is_pending():
    ready, closer = socket.socketpair()
    events: list[str] = []

    class _EmptySocket:
        def fileno(self):
            return ready.fileno()

        def setblocking(self, flag):
            pass

        def accept(self):
            events.append("accept")
            ready.recv(1)
            raise BlockingIOError

        def close(self):
            ready.close()

    class _Mutex:
        def acquire(self, timeout_s):
            events.append("acquire")
            return True

        def release(self):
            events.append("release")

    closer.send(b"\0")
    sock = LockedAcceptSocket(_EmptySocket(), _Mutex())
    try:
        deadline = time.monotonic() + 5
        while "release" not in events:
            assert time.monotonic() < deadline
            time.sleep(0.005)
    finally:
        sock.close()
        closer.close()
    assert events[:3] == ["acquire", "accept", "release"]


def test_a_held_mutex_does_not_block_the_event_loop_and_accepts_once_released():
    with _listening() as listener:
        address = listener.getsockname()
        client = socket.create_connection(address, timeout=5)
        attempted = threading.Event()
        allowed = threading.Event()
        timeouts: list[float] = []
        releases: list[bool] = []

        class _DeferredMutex:
            def acquire(self, timeout_s):
                timeouts.append(timeout_s)
                attempted.set()
                return allowed.is_set()

            def release(self):
                releases.append(True)

        sock = LockedAcceptSocket(listener, _DeferredMutex())
        try:
            async def run():
                loop = asyncio.get_running_loop()
                accepted = loop.create_future()

                class _Protocol(asyncio.Protocol):
                    def connection_made(self, transport):
                        if not accepted.done():
                            accepted.set_result(transport)

                server = await loop.create_server(_Protocol, sock=sock)
                try:
                    assert await asyncio.to_thread(attempted.wait, 5)
                    ticks = asyncio.Event()
                    loop.call_soon(ticks.set)
                    await asyncio.wait_for(ticks.wait(), 1)
                    assert not accepted.done()
                    assert 0 < len(timeouts) < 100
                    assert all(0 < timeout_s <= 0.1 for timeout_s in timeouts)
                    allowed.set()
                    transport = await asyncio.wait_for(accepted, 5)
                    transport.close()
                finally:
                    server.close()
                    await server.wait_closed()

            asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)
            assert releases
        finally:
            sock.close()
            client.close()


class _FakeKernel32:
    def __init__(self, result):
        self.result = result
        self.timeout_ms = None
        self.closed: list[int] = []

    def WaitForSingleObject(self, handle, timeout_ms):
        self.timeout_ms = timeout_ms
        return self.result

    def CloseHandle(self, handle):
        self.closed.append(handle)
        return 1


@pytest.mark.parametrize(("result", "acquired"), [
    (0x00000102, False),
    (0x00000000, True),
    (0x00000080, True),
], ids=["timeout", "owned", "abandoned"])
def test_the_accept_mutex_waits_a_bounded_time_and_takes_an_abandoned_mutex(monkeypatch, result, acquired):
    kernel = _FakeKernel32(result)
    monkeypatch.setattr(serve_accept, "_kernel32", kernel)
    mutex = AcceptMutex(123, "Local\\optics-test")
    try:
        assert mutex.acquire() is acquired
        assert kernel.timeout_ms == 50
    finally:
        mutex.close()
    assert kernel.closed == [123]
