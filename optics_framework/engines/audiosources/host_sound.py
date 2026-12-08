"""The sound of any device through an input of this computer: a microphone, a USB sound card, a cable from a headphone jack."""
import time
from typing import Any, Optional

from optics_framework.common.audio_interface import AudioSink, AudioSourceInterface
from optics_framework.common.error import Code, OpticsError

CHANNEL = "input"


def _sounddevice() -> Any:
    try:
        import sounddevice
    except (ImportError, OSError) as error:
        raise OpticsError(
            Code.E0501,
            message="The host_sound audio source needs the sounddevice package; install it with: optics setup --install host_sound",
            cause=error,
        ) from error
    return sounddevice


class HostSound(AudioSourceInterface):
    NAME = "host_sound"
    ACCEPTS_ANY_DRIVER = True

    def __init__(self, driver: Any = None, config: Optional[dict] = None) -> None:
        capabilities = (config or {}).get("capabilities") or {}
        self._input: Optional[str] = capabilities.get("input")
        self._stream: Any = None
        if self._input is None:
            return
        names = [device["name"] for device in _sounddevice().query_devices() if device["max_input_channels"] > 0]
        if self._input not in names:
            raise OpticsError(
                Code.E0501,
                message=f"This computer has no sound input named '{self._input}'; its inputs are: {', '.join(names) or 'none'}",
            )

    def listen(self, sink: AudioSink) -> None:
        if self._input is None:
            raise NotImplementedError("host_sound has no capabilities.input, so it does not record")
        sounddevice = _sounddevice()

        def heard(block: Any, _frames: int, _time: Any, status: Any) -> None:
            self._lost += bool(status.input_overflow)
            sink.sound(block[:, 0].copy(), rate, CHANNEL, time.monotonic(), self._lost)

        self._lost = 0
        try:
            self._stream = sounddevice.InputStream(device=self._input, channels=1, dtype="float32", callback=heard)
            rate = round(self._stream.samplerate)
            self._stream.start()
        except sounddevice.PortAudioError as error:
            raise OpticsError(Code.E0501, message=f"The sound input '{self._input}' did not open", cause=error) from error
        sink.link(CHANNEL, True, time.monotonic())

    def close(self) -> None:
        if self._stream is not None:
            self._stream.close()
            self._stream = None
