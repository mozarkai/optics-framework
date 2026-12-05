"""The page read a block holds: shared inside it, per thread, never across an action, and new once the screen moves."""
import threading

import pytest

from optics_framework.common.page_reads import drop_page_reads, fresh_page_reads, one_page_read, page_read
from optics_framework.common.strategies import changing_screen, drop_held_frames, one_capture_per_source


class Screen:
    """A reader whose every read shows the next screen, so a held read and a new one tell apart."""

    def __init__(self):
        self.reads = 0

    def read(self):
        return page_read(self, self._next)

    def _next(self):
        self.reads += 1
        return f"screen {self.reads}"


def test_a_block_shares_its_first_read_and_a_nested_block_shares_it_too():
    screen = Screen()
    with one_page_read():
        first = screen.read()
        with one_page_read():
            assert screen.read() == first
        assert screen.read() == first
    assert screen.read() == "screen 2", "outside the block every read is new"


def test_each_reader_holds_its_own_read():
    one, other = Screen(), Screen()
    with one_page_read():
        assert (one.read(), other.read(), one.read()) == ("screen 1", "screen 1", "screen 1")


def test_a_read_that_raises_is_not_held():
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionError("the device did not answer")
        return "screen"
    reader = object()
    with one_page_read():
        with pytest.raises(ConnectionError):
            page_read(reader, flaky)
        assert (page_read(reader, flaky), page_read(reader, flaky), len(calls)) == ("screen", "screen", 2)


@pytest.mark.parametrize("change", [drop_page_reads, fresh_page_reads, changing_screen, drop_held_frames],
                         ids=["drop", "an action", "an action through changing_screen", "a moved screen"])
def test_a_changed_screen_is_read_again(change):
    screen = Screen()
    with one_capture_per_source(), one_page_read():
        screen.read()
        moved = change()
        if moved is not None:
            with moved:
                pass
        assert screen.read() == "screen 2"


def test_an_action_that_reads_twice_reads_the_screen_twice_and_holds_neither():
    """Read, act, read again inside one action: each read sees the screen as it is then, and the step after it reads anew."""
    screen = Screen()
    with one_page_read():
        screen.read()
        with fresh_page_reads():
            assert (screen.read(), screen.read()) == ("screen 2", "screen 3")
        assert screen.read() == "screen 4"


def test_a_thread_never_sees_another_threads_read():
    screen = Screen()
    entered, seen = threading.Barrier(2), {}

    def look(name):
        with one_page_read():
            entered.wait(5)
            seen[name] = screen.read()
            entered.wait(5)
            seen[name + " again"] = screen.read()
    threads = [threading.Thread(target=look, args=(n,)) for n in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert seen["a"] != seen["b"], "each thread read its own screen"
    assert seen["a again"] == seen["a"], "a thread's second read is its own held read"
    assert seen["b again"] == seen["b"], "a thread's second read is its own held read"
