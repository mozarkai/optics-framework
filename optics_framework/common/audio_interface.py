from abc import ABC, abstractmethod
from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class Sound:
    """Mono samples in [-1, 1] that begin ``start`` seconds after the source began listening."""

    samples: np.ndarray
    rate: int
    start: float

    @property
    def end(self) -> float:
        return self.start + len(self.samples) / self.rate

    def at_rate(self, rate: int) -> "Sound":
        """The same sound with ``rate`` samples a second, band-limited so higher pitches do not fold into speech."""
        if rate == self.rate:
            return self
        count = round(len(self.samples) * rate / self.rate)
        if not count:
            return Sound(np.zeros(0, np.float32), rate, self.start)
        spectrum = np.fft.rfft(self.samples)[: count // 2 + 1]
        samples = np.fft.irfft(spectrum, count) * (count / len(self.samples))
        return Sound(samples.astype(np.float32), rate, self.start)


class AudioSourceInterface(ABC):
    """Listens to the device from the moment it is built until ``close``, and keeps the recent past."""

    @abstractmethod
    def heard(self, since: float) -> Sound:
        """The sound from ``since`` seconds after listening began until now, or from the oldest sound kept."""

    def close(self) -> None:
        """Stop listening and release the input."""
