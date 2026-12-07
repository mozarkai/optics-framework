"""Closing a TN3270 transport must end a connect that is still waiting on the host."""

from __future__ import annotations

import threading
import time

from optics_framework.engines.drivers.tn3270_transport import ConnectionSpec, TnzTransport


def test_closing_the_transport_ends_a_connect_waiting_for_its_first_screen(monkeypatch):
    reached_wait = threading.Event()

    class _SilentHost:
        """A tnz client whose host keeps the keyboard locked and never sends a screen."""

        pwait = False
        system_lock_wait = True
        seslost = None
        curadd = 0
        plane_fa = b""
        plane_dc = b""

        def connect(self, **_kwargs):
            pass

        def wait(self, timeout=0):
            reached_wait.set()
            time.sleep(min(timeout, 0.01))

        def shutdown(self):
            pass

    transport = TnzTransport(ConnectionSpec(host="unused.invalid", port=23, connect_timeout_s=5))
    monkeypatch.setattr(transport, "_create_tnz", _SilentHost)
    connecting = threading.Thread(target=transport.connect, daemon=True)
    connecting.start()
    try:
        assert reached_wait.wait(5), "connect never reached the wait for a screen"
        started = time.monotonic()
        transport.close()
        waited = time.monotonic() - started
    finally:
        connecting.join(timeout=10)
    assert waited < 1.5
    assert not connecting.is_alive()
