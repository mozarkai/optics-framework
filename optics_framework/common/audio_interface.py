"""What an audio source gives a session: the sound of the device, and the state of the link that carries it."""
from abc import ABC, abstractmethod
from typing import Protocol

import numpy as np


class AudioSink(Protocol):
    """Where a source puts what it hears; times are ``time.monotonic`` on the host."""

    def sound(self, samples: np.ndarray, rate: int, channel: str, at: float, lost: int = 0) -> None:
        """Mono samples from -1 to 1 that arrived at ``at``; ``lost`` is the source's count of lost blocks so far."""

    def link(self, channel: str, up: bool, at: float) -> None:
        """``channel`` can or cannot carry sound from ``at``. A link that is up and sends nothing is silence."""


class AudioSourceInterface(ABC):
    """Records from one device. A source that only raises ``NotImplementedError`` in ``listen`` is skipped."""

    NAME: str

    @abstractmethod
    def listen(self, sink: AudioSink) -> None:
        """Start to send the device's sound to ``sink``, and go on until ``close``."""

    @abstractmethod
    def close(self) -> None:
        """Stop, and release the device."""
