"""Keeps open the session of each device that waits for its turn in a run of several devices."""
import threading
import time
from contextlib import contextmanager, nullcontext
from typing import Iterable, Iterator, Optional

from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.utils import env_number

IDLE_ENV = "OPTICS_DEVICE_IDLE_S"
# A device hub ends a phone session that gets no command for about 600 s.
DEFAULT_IDLE_S = 240.0
# A keep-alive command that hangs on a dead server must not hold the end of the session for a whole idle period.
STOP_WAIT_S = 10.0


class IdleDevices:
    """Sends one cheap command to a device that got none for ``OPTICS_DEVICE_IDLE_S``, and none to the device in use."""

    def __init__(self) -> None:
        self._drivers: dict[str, list[DriverInterface]] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._since: dict[str, float] = {}
        self._in_use: Optional[str] = None
        self._idle_s = DEFAULT_IDLE_S
        self._left_after_s = 0.0
        # The keep-alive command moves _since, so the time of the caller's last call has its own clock.
        self._asked = time.monotonic()
        self._calling: set[Optional[str]] = set()
        self._stopped = threading.Event()
        self._threads: list[threading.Thread] = []

    def watch(self, drivers: dict[str, Iterable[DriverInterface]], left_after_s: float = 0) -> None:
        """Start to keep open the drivers of each device, by its identifier; a device alone never waits.

        With ``left_after_s``, no device is kept open while the caller sent no call for that long."""
        self._left_after_s = left_after_s
        self._drivers = {identifier: list(found) for identifier, found in drivers.items()}
        self._locks = {identifier: threading.Lock() for identifier in drivers}
        self._since = dict.fromkeys(drivers, time.monotonic())
        waiting = [identifier for identifier, found in self._drivers.items() if found]
        self._idle_s = env_number(IDLE_ENV, DEFAULT_IDLE_S)
        if len(waiting) > 1 and self._idle_s:
            # A thread for each device: a server that does not answer holds only the command of its own device.
            self._threads = [threading.Thread(target=self._watch, args=(identifier,), name="optics-idle-devices", daemon=True)
                             for identifier in waiting]
            for thread in self._threads:
                thread.start()

    def use(self, identifier: str) -> None:
        """The next steps run on ``identifier``: the device before it starts to wait."""
        # The lock waits for a command this device is being sent now, so a step never runs beside one.
        with self._locks[identifier]:
            if self._in_use is not None:
                self._since[self._in_use] = time.monotonic()
            self._in_use = identifier

    @contextmanager
    def busy(self, identifier: Optional[str]) -> Iterator[None]:
        """Use a device outside the turns of a run, such as a read of one that waits: its keep-alive command never runs beside it."""
        lock = self._locks.get(identifier)
        with lock or nullcontext():
            self._calling.add(identifier)
            try:
                yield
            finally:
                self._calling.discard(identifier)
                self._asked = time.monotonic()
                if lock is not None:
                    self._since[identifier] = self._asked

    def asked(self) -> None:
        """The caller sent a call that uses no device, such as a read of the store: it has not left."""
        self._asked = time.monotonic()

    def forget(self, identifier: str, *, wait: bool = True) -> None:
        """Stop to keep ``identifier`` open; when ``wait`` is false, detach without blocking on active device work."""
        lock = self._locks.get(identifier)
        if lock is None:
            self._drivers.pop(identifier, None)
            return
        if wait:
            with lock:
                self._drivers.pop(identifier, None)
            return
        if lock.acquire(blocking=False):
            try:
                self._drivers.pop(identifier, None)
            finally:
                lock.release()
            return
        self._drivers.pop(identifier, None)

    def stop(self) -> None:
        self._stopped.set()
        deadline = time.monotonic() + STOP_WAIT_S
        for thread in self._threads:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))

    def _watch(self, identifier: str) -> None:
        answers, left = True, False
        while answers and not self._stopped.wait(self._idle_s / 4):
            if self._stopped.is_set() or identifier not in self._drivers:
                return
            with self._locks[identifier]:
                if self._stopped.is_set() or identifier not in self._drivers:
                    return
                was_left, left = left, self._left()
                if left and not was_left:
                    internal_logger.warning(
                        "Device %s gets no keep-alive command until the next call: no call came for a session of its start call for %s s.",
                        identifier, self._left_after_s)
                if not left and self._waited(identifier):
                    self._since[identifier] = time.monotonic()
                    answers = self._answers(identifier)

    def _left(self) -> bool:
        """The caller set a limit, sent no call for that long, and none of its calls runs now."""
        return bool(self._left_after_s) and not self._calling and time.monotonic() - self._asked >= self._left_after_s

    def _waited(self, identifier: str) -> bool:
        return identifier != self._in_use and time.monotonic() - self._since[identifier] >= self._idle_s

    def _answers(self, identifier: str) -> bool:
        try:
            for driver in self._drivers[identifier]:
                driver.keep_alive()
        except Exception as error:  # NOSONAR - a driver raises its backend's own errors
            # A session that is gone, or a server with no such command: the next command would fail the same way.
            internal_logger.warning("Device %s did not answer while it waited for its turn: %s", identifier, error)
            return False
        return True
