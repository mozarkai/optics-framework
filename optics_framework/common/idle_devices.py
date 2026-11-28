"""Keeps open the session of each device that waits for its turn in a run of several devices."""
import os
import threading
import time
from typing import Iterable, Optional

from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.logging_config import internal_logger

IDLE_ENV = "OPTICS_DEVICE_IDLE_S"
# A device hub ends a phone session that gets no command for about 600 s.
DEFAULT_IDLE_S = 240.0


class IdleDevices:
    """Sends one cheap command to a device that got none for ``OPTICS_DEVICE_IDLE_S``, and none to the device in use."""

    def __init__(self) -> None:
        self._drivers: dict[str, list[DriverInterface]] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._since: dict[str, float] = {}
        self._in_use: Optional[str] = None
        self._idle_s = DEFAULT_IDLE_S
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._watch, name="optics-idle-devices", daemon=True)

    def watch(self, drivers: dict[str, Iterable[DriverInterface]]) -> None:
        """Start to keep open the drivers of each device, by its identifier; a device alone never waits."""
        self._drivers = {identifier: list(found) for identifier, found in drivers.items()}
        self._locks = {identifier: threading.Lock() for identifier in drivers}
        self._since = dict.fromkeys(drivers, time.monotonic())
        if sum(1 for found in self._drivers.values() if found) > 1:
            self._idle_s = float(os.environ.get(IDLE_ENV, DEFAULT_IDLE_S))
            self._thread.start()

    def use(self, identifier: str) -> None:
        """The next steps run on ``identifier``: the device before it starts to wait."""
        # The lock waits for a command this device is being sent now, so a step never runs beside one.
        with self._locks[identifier]:
            if self._in_use is not None:
                self._since[self._in_use] = time.monotonic()
            self._in_use = identifier

    def stop(self) -> None:
        self._stopped.set()
        if self._thread.is_alive():
            self._thread.join(timeout=self._idle_s)

    def _watch(self) -> None:
        while not self._stopped.wait(self._idle_s / 4):
            for identifier in list(self._drivers):
                with self._locks[identifier]:
                    if identifier != self._in_use and time.monotonic() - self._since[identifier] >= self._idle_s:
                        self._since[identifier] = time.monotonic()
                        self._send(identifier)

    def _send(self, identifier: str) -> None:
        try:
            for driver in self._drivers[identifier]:
                driver.keep_alive()
        except Exception as error:  # NOSONAR - a driver raises its backend's own errors
            # A session that is gone, or a server with no such command: the next command would fail the same way.
            internal_logger.warning("Device %s did not answer while it waited for its turn: %s", identifier, error)
            del self._drivers[identifier]
