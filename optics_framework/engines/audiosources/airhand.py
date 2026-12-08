"""The sound of the device that an airhand board drives: its media sound and its calls, with no cable."""
import threading
import time
from typing import Any, Optional

import numpy as np

from optics_framework.common.audio_interface import AudioSink, AudioSourceInterface
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger

try:
    import airhand
except ImportError:  # pragma: no cover - the ble driver, which this source needs, reports the missing package
    airhand = None

CHANNELS = ("media", "call")
RETRY_S = 1.0


class Airhand(AudioSourceInterface):
    NAME = "airhand"
    REQUIRED_DRIVER_TYPE = "ble"

    def __init__(self, driver: Any = None, config: Optional[dict] = None) -> None:
        if driver is None:
            raise OpticsError(
                Code.E0501,
                message="The airhand audio source records through the board of the ble driver; enable ble in driver_sources",
            )
        self._driver = driver
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def listen(self, sink: AudioSink) -> None:
        self._thread = threading.Thread(target=self._record, args=(sink,), name="airhand-audio", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=RETRY_S)

    def _record(self, sink: AudioSink) -> None:
        board = self._driver.sound_board()
        while not self._stop.is_set():
            try:
                with board.stream_audio(events=True) as items:
                    for item in items:
                        self._pass_on(item, sink)
            except airhand.WrongFirmware as error:
                internal_logger.warning("The airhand audio source stopped: %s", error)
                return
            except (airhand.AirhandError, OSError) as error:
                if not self._stop.is_set():
                    internal_logger.debug("The board's sound stopped, and starts again: %s", error)
            finally:
                for channel in CHANNELS:
                    sink.link(channel, False, time.monotonic())
            self._stop.wait(RETRY_S)

    def _pass_on(self, item: Any, sink: AudioSink) -> None:
        if isinstance(item, airhand.LinkEvent):
            sink.link(item.link, item.state != "idle", item.at)
            return
        samples = np.frombuffer(item.pcm, dtype="<i2").reshape(-1, item.channels).mean(axis=1) / 32768
        sink.sound(samples.astype(np.float32), item.sample_rate, item.channel, item.at, item.dropped)
