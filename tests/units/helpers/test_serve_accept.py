"""The shared accept mutex proxy for Windows workers (``optics_framework/helper/serve_accept.py``)."""
import pytest

from optics_framework.helper.serve_accept import LockedAcceptSocket


class _Mutex:
    def __init__(self, events):
        self.events = events

    def acquire(self):
        self.events.append("acquire")

    def release(self):
        self.events.append("release")


class _Socket:
    family = "family"
    type = "type"

    def __init__(self, events):
        self.events = events

    def accept(self):
        self.events.append("accept")
        return "connection", ("127.0.0.1", 1234)

    def fileno(self):
        return 7

    def close(self):
        self.events.append("close")


def test_accept_takes_the_mutex_and_forwards_socket_operations():
    events = []
    sock = LockedAcceptSocket(_Socket(events), _Mutex(events))

    assert sock.accept() == ("connection", ("127.0.0.1", 1234))
    assert (sock.family, sock.type, sock.fileno()) == ("family", "type", 7)
    sock.close()

    assert events == ["acquire", "accept", "release", "close"]


def test_accept_releases_the_mutex_when_no_connection_is_pending():
    events = []

    class _EmptySocket(_Socket):
        def accept(self):
            events.append("accept")
            raise BlockingIOError

    sock = LockedAcceptSocket(_EmptySocket(events), _Mutex(events))
    with pytest.raises(BlockingIOError):
        sock.accept()

    assert events == ["acquire", "accept", "release"]
