"""The SOCKS5 guard that a remote caller's browser connects through, driven over real loopback sockets."""
import asyncio
import socket
import struct
import threading

import pytest

from optics_framework.common.caller_policy import ENV_BROWSER_ALLOWED_HOSTS, BrowserNetworkGuard

pytestmark = pytest.mark.black_box

ANSWER = b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello"
STOP_S = 5.0  # a session's stop waits for its guard, and the builder page gives that stop 30 s


def open_a_tunnel(guard_port: int, site_port: int) -> tuple[socket.socket, bytes]:
    """A browser connection through the guard to the site, once the site's answer is there to read."""
    browser = socket.create_connection(("127.0.0.1", guard_port), timeout=STOP_S)
    browser.sendall(b"\x05\x01\x00")
    assert browser.recv(2) == b"\x05\x00"
    browser.sendall(b"\x05\x01\x00\x01" + socket.inet_aton("127.0.0.1") + struct.pack("!H", site_port))
    assert browser.recv(10)[:2] == b"\x05\x00"
    return browser, browser.recv(len(ANSWER), socket.MSG_PEEK)


def drop(browser: socket.socket) -> None:
    """As Chrome can: send nothing more, then drop the connection with a reset, the site's answer still unread."""
    browser.shutdown(socket.SHUT_WR)
    browser.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    browser.close()


async def test_the_browser_guard_stops_after_the_browser_resets_a_tunnel_it_half_closed(monkeypatch):
    monkeypatch.setenv(ENV_BROWSER_ALLOWED_HOSTS, "127.0.0.1")
    done = threading.Event()
    with socket.create_server(("127.0.0.1", 0)) as site:

        def answer_and_hold() -> None:
            conn, _ = site.accept()
            with conn:
                conn.sendall(ANSWER)
                done.wait(STOP_S * 2)

        holder = threading.Thread(target=answer_and_hold, daemon=True)
        holder.start()
        guard = BrowserNetworkGuard()
        await guard.start()
        stopping = None
        try:
            browser, unread = await asyncio.to_thread(open_a_tunnel, guard.port, site.getsockname()[1])
            assert unread  # the site's answer came through the guard
            assert ANSWER.startswith(unread)
            # On the guard's own loop thread: the half-close and the reset both arrive before the guard can act on the
            # half-close, as when Chrome drops a connection while that loop is busy.
            drop(browser)
            stopping = asyncio.create_task(guard.stop())
            finished, _ = await asyncio.wait({stopping}, timeout=STOP_S)
            assert stopping in finished, f"the guard was still stopping {STOP_S:g}s after the browser reset its tunnel"
            stopping.result()  # a stop that raised fails the test too
        finally:
            if stopping is not None:
                stopping.cancel()
                await asyncio.gather(stopping, return_exceptions=True)
            done.set()
            holder.join(STOP_S)
