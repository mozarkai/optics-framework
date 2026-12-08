"""One page read per screen: inside ``one_page_read``, every reader of a page shares the first read of it.

A page source is the costliest read a driver makes (about 240 ms a ``getPageSource`` on Android, #879). A step that
looks at one screen several times, through the popup guard, two lookups, an assertion's strategies and the boxes of its
hits, or an element list with the page source it came from, reads that screen once. The read is dropped when the screen
changes: ``drop_page_reads`` after an action or a poll, and inside ``fresh_page_reads`` (around an action) nothing is
held. Reads are held per thread and per reader, and never for longer than the outermost block, so nothing outside the
block, and no other thread, can see them. ``asyncio.to_thread`` copies a ``ContextVar``'s value, so a mutable hold in
one would be shared by every thread it was copied into; a ``threading.local`` is not.
"""
from __future__ import annotations

import threading
from collections.abc import Hashable
from contextlib import contextmanager
from typing import Any, Callable, Iterator

_state = threading.local()


@contextmanager
def one_page_read() -> Iterator[None]:
    """Inside, each reader's page is read once and shared, on this thread; a nested block shares the outer one's reads,
    which are dropped when the outermost block ends."""
    depth = getattr(_state, "depth", 0)
    if depth == 0:
        _state.held = {}
    _state.depth = depth + 1
    try:
        yield
    finally:
        _state.depth = depth
        if depth == 0:
            _state.held = None


def drop_page_reads() -> None:
    """The screen has moved on: the next read of each page is new."""
    held = getattr(_state, "held", None)
    if held:
        held.clear()


@contextmanager
def fresh_page_reads() -> Iterator[None]:
    """Around an action: what was held is dropped, and every read inside is new and kept by no one, so what is read
    after it is new again."""
    drop_page_reads()
    _state.acting = getattr(_state, "acting", 0) + 1
    try:
        yield
    finally:
        _state.acting -= 1


def page_read(
    reader: Any,
    read: Callable[[], Any],
    *,
    context: Hashable = None,
    accepts: Callable[[Any], bool] | None = None,
) -> Any:
    """Reuse a read held for this reader and context if it meets the caller's requirements.

    A successful replacement becomes the held read. A read that raises leaves the hold as it was.
    """
    held = getattr(_state, "held", None)
    if held is None or getattr(_state, "acting", 0):
        return read()
    key = (id(reader), context)
    previous = held.get(key)
    if previous is None or (accepts is not None and not accepts(previous[1])):
        held[key] = (reader, read())  # the reader is kept with its read, so its id cannot be reused meanwhile
    return held[key][1]
