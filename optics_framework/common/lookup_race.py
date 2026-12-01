"""The strategies of one lookup, in turn or in a race: a lookup in the app and a read of the screen look at once, so a step
waits for the fastest strategy that finds its element, not for the sum of the ones before it."""
import contextvars
import queue
import threading
from collections.abc import Callable, Generator, Iterator
from contextlib import closing
from typing import Any

from optics_framework.common import keyword_outcome, test_context
from optics_framework.common.error import OpticsError
from optics_framework.common.session_liveness import raise_if_session_dead

# A lookup in the app answers at once or waits for its element. A read of the screen (OCR, template matching) starts beside
# it after this long, so an element only the screen shows costs no app timeout, and a quick hit in the app costs no read.
SCREEN_READ_HEAD_START_S = 1.0
_WAKE_S = 0.5

Ladder = list[tuple[int, Any]]
Look = Callable[[Any], Any]


class Misses:
    """The errors of the strategies that found nothing, by their place in the ladder, so a lookup that races its strategies
    fails with the error that looking in turn gives."""

    def __init__(self, explains: Callable[[Any], bool], is_blind: Callable[[Exception], bool]):
        self._explains, self._is_blind = explains, is_blind
        self._errors: dict[int, Exception] = {}
        self._blind: dict[int, Exception] = {}

    def add(self, place: int, strategy: Any, error: Exception) -> None:
        if self._explains(strategy):
            self._errors[place] = error
        if self._is_blind(error):
            self._blind[place] = error

    @property
    def last(self) -> Exception | None:
        return self._errors[max(self._errors)] if self._errors else None

    @property
    def blind(self) -> Exception | None:
        return self._blind[max(self._blind)] if self._blind else None


def in_turn(strategies: Ladder, look: Look, misses: Misses) -> Iterator[Any]:
    """Each strategy looks once the act on the result before it has failed."""
    for place, strategy in strategies:
        try:
            result = look(strategy)
        except Exception as e:
            raise_if_session_dead(e)
            misses.add(place, strategy, e)
            continue
        if result:
            yield result


def race(app: Ladder, screen: Ladder, look: Look, misses: Misses) -> Iterator[Any]:
    """The app's lookups and the screen reads look at once, each lane in turn, and a hit is yielded when it is found.
    The screen reads wait SCREEN_READ_HEAD_START_S, or until the app's lookups are done. Closing stops both lanes."""
    outbox: queue.SimpleQueue = queue.SimpleQueue()
    stop = threading.Event()
    app_lane, screen_lane = _Lane(app, look, misses, outbox, stop), _Lane(screen, look, misses, outbox, stop)
    head_start = threading.Timer(SCREEN_READ_HEAD_START_S, screen_lane.start)
    head_start.daemon = True
    running = 2
    try:
        app_lane.start()
        head_start.start()
        while running:
            lane, item = _next_from(outbox)
            if isinstance(item, OpticsError):
                raise item
            if item is None:
                running -= 1
                screen_lane.start()
                continue
            keyword_outcome.looked(item.strategy, True)
            yield item
            lane.more.set()
    finally:
        head_start.cancel()
        stop.set()
        app_lane.more.set()
        screen_lane.more.set()


def ahead(first: Any, rest: Generator[Any, None, None]) -> Generator[Any, None, None]:
    """``first``, then what ``rest`` yields; closing it closes ``rest``, which stops a strategy that still looks."""
    with closing(rest):
        yield first
        yield from rest


class _Lane:
    """Strategies that look in turn in a thread of their own. After a hit, the next one looks only when the step asks for
    more: when its act on the hit failed."""

    def __init__(self, strategies: Ladder, look: Look, misses: Misses, outbox: queue.SimpleQueue, stop: threading.Event):
        self._strategies, self._look, self._misses, self._outbox, self._stop = strategies, look, misses, outbox, stop
        self.more = threading.Event()
        self._context = contextvars.copy_context()
        self._thread: threading.Thread | None = None
        self._starting = threading.Lock()

    def start(self) -> None:
        with self._starting:
            if self._thread is None:
                self._thread = threading.Thread(target=self._context.run, args=(self._run,), name="optics-lookup", daemon=True)
                self._thread.start()

    def _run(self) -> None:
        test_context.lookup_stop.set(self._stop)
        with keyword_outcome.apart():
            for place, strategy in self._strategies:
                if self._stop.is_set():
                    return
                try:
                    result = self._look(strategy)
                except Exception as e:  # noqa: BLE001 - a miss hands the turn to the next strategy as in the ladder
                    try:
                        raise_if_session_dead(e)
                    except OpticsError as dead:
                        self._outbox.put((self, dead))
                        return
                    self._misses.add(place, strategy, e)
                    continue
                if result:
                    self._outbox.put((self, result))
                    self.more.wait()
                    self.more.clear()
        self._outbox.put((self, None))


def _next_from(outbox: queue.SimpleQueue) -> Any:
    # A wait with a timeout lets Ctrl-C stop the step on Windows, where a lock wait without one cannot be interrupted.
    while True:
        try:
            return outbox.get(timeout=_WAKE_S)
        except queue.Empty:
            continue
