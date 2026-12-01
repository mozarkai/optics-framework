"""Sound from an input device of this computer.

A microphone beside a phone, TV or speaker hears the device as a person would. A loopback input, such as
BlackHole on macOS, a PulseAudio or PipeWire monitor on Linux or VB-Cable on Windows, carries what an
emulator, a simulator, a browser or a desktop app on this computer plays.
"""
import threading
from collections import deque
from typing import Any

import numpy as np

from optics_framework.common.audio_interface import AudioSourceInterface, Sound
from optics_framework.common.error import Code, OpticsError

try:
    import sounddevice as sd

    _IMPORT_ERROR: Exception | None = None
except (ImportError, OSError) as exc:  # OSError: sounddevice is installed but the PortAudio library is not
    sd = None  # type: ignore[assignment]
    _IMPORT_ERROR = exc

KEEP_S = 120.0
BLOCK_S = 0.05


class AudioInput(AudioSourceInterface):
    """Listens from when the session starts, keeping the last ``KEEP_S`` seconds in memory and nothing on disk.

    ``capabilities.device`` names the input: a part of its name, or its index in ``python -m sounddevice``.
    Without it, the computer's default input is used. Only the first channel is read.
    """

    def __init__(self, config: dict[str, Any] | None = None):
        if sd is None:
            raise OpticsError(
                Code.E0601, message="The audio_input source is not installed.", cause=_IMPORT_ERROR,
                hint="optics setup --install audio-input (on Linux, also install the libportaudio2 package)",
            )
        caps = (config or {}).get("capabilities") or {}
        index, device = _input_device(caps.get("device"))
        self.name: str = device["name"]
        self.rate = int(device["default_samplerate"])
        self._keep = int(KEEP_S * self.rate)
        self._blocks: deque[tuple[int, np.ndarray]] = deque()
        self._total = 0
        self._drops: deque[int] = deque()
        self._lock = threading.Lock()
        try:
            self._stream = sd.InputStream(
                device=index, channels=1, samplerate=self.rate, dtype="float32",
                blocksize=int(BLOCK_S * self.rate), callback=self._hear,
            )
        except sd.PortAudioError as e:
            raise OpticsError(Code.E0501, message=f"Cannot listen to the input '{self.name}'.", cause=e) from e
        try:
            self._stream.start()
        except sd.PortAudioError as e:
            self._stream.close()
            raise OpticsError(Code.E0501, message=f"Cannot listen to the input '{self.name}'.", cause=e) from e

    def _hear(self, block: np.ndarray, frames: int, _time: Any, status: Any) -> None:
        with self._lock:
            if getattr(status, "input_overflow", False):
                self._drops.append(self._total)
            self._blocks.append((self._total, block[:frames, 0].copy()))
            self._total += frames
            while self._blocks and self._blocks[0][0] + len(self._blocks[0][1]) <= self._total - self._keep:
                self._blocks.popleft()
            while self._drops and self._drops[0] < self._total - self._keep:
                self._drops.popleft()

    def heard(self, since: float) -> Sound:
        first = int(since * self.rate)
        with self._lock:
            blocks = [(start, block) for start, block in self._blocks if start + len(block) > first]
            drops = list(self._drops)
            total = self._total
        if not blocks:
            return Sound(np.zeros(0, np.float32), self.rate, min(first, total) / self.rate)
        first = max(first, blocks[0][0])
        samples = np.concatenate([block for _, block in blocks])[first - blocks[0][0]:]
        return Sound(samples, self.rate, first / self.rate, sum(drop >= first for drop in drops))

    def close(self) -> None:
        try:
            self._stream.stop()
        finally:
            self._stream.close()


def _input_device(wanted: Any) -> tuple[int, dict]:
    """The index and details of the input that ``wanted`` names: an index, a part of its name, or None for the default."""
    inputs = [device for device in sd.query_devices() if device["max_input_channels"] > 0]
    if not inputs:
        raise OpticsError(Code.E0501, message="This computer has no audio input to listen with.")
    names = ", ".join(f"{device['index']}: {device['name']}" for device in inputs)
    if wanted is None or str(wanted).strip() == "":
        try:
            device = sd.query_devices(kind="input")
        except (ValueError, sd.PortAudioError) as e:
            raise OpticsError(
                Code.E0501, message=f"This computer has no default audio input. Set capabilities.device to one of: {names}.",
                cause=e,
            ) from e
        return device["index"], device
    text = str(wanted).strip()
    if text.isdigit():
        matches = [device for device in inputs if device["index"] == int(text)]
    else:
        exact = [device for device in inputs if device["name"].casefold() == text.casefold()]
        matches = exact or [device for device in inputs if text.casefold() in device["name"].casefold()]
    if len(matches) != 1:
        problem = "names several audio inputs" if matches else "names no audio input"
        raise OpticsError(Code.E0501, message=f"capabilities.device '{text}' {problem}. The inputs are {names}.")
    return matches[0]["index"], matches[0]
