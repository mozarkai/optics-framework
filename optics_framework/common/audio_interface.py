from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class Sound:
    """Mono samples in [-1, 1] that begin ``start`` seconds after the source began listening.

    ``dropped`` counts the times the input lost samples inside this sound, so words may be missing from it.
    """

    samples: np.ndarray
    rate: int
    start: float
    dropped: int = 0

    @property
    def end(self) -> float:
        return self.start + len(self.samples) / self.rate

    def at_rate(self, rate: int) -> "Sound":
        """The same sound with ``rate`` samples a second, band-limited so higher pitches do not fold into speech."""
        if rate == self.rate:
            return self
        size = len(self.samples)
        count = round(size * rate / self.rate)
        if not count:
            return Sound(np.zeros(0, np.float32), rate, self.start, self.dropped)
        spectrum = np.zeros(count // 2 + 1, complex)
        shared = min(size, count)
        spectrum[: shared // 2 + 1] = np.fft.rfft(self.samples)[: shared // 2 + 1]
        if shared % 2 == 0 and size != count:
            # The shorter length's Nyquist bin stands for two frequencies in the longer one: join them, or split it.
            spectrum[shared // 2] *= 2.0 if count < size else 0.5
        samples = np.fft.irfft(spectrum, count) * (count / size)
        return Sound(samples.astype(np.float32), rate, self.start, self.dropped)


def close_all(sources: Iterable["AudioSourceInterface"]) -> None:
    """Close every source, even after one fails to close, then raise the first failure."""
    failures = []
    for source in sources:
        try:
            source.close()
        except Exception as e:  # noqa: BLE001 - the rest must still close
            failures.append(e)
    if failures:
        raise failures[0]


class AudioSourceInterface(ABC):
    """Listens to the device from the moment it is built until ``close``, and keeps the recent past."""

    @abstractmethod
    def heard(self, since: float) -> Sound:
        """The sound from ``since`` seconds after listening began until now, or from the oldest sound kept."""

    def close(self) -> None:
        """Stop listening and release the input."""
