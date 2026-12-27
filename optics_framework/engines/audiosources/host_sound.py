"""The sound of any device through an input of this computer: a microphone, a USB sound card, a cable from a headphone jack."""
import threading
import time
from typing import Any, NoReturn, Optional

import numpy as np

from optics_framework.common.audio_interface import AudioSink, AudioSourceInterface
from optics_framework.common.error import Code, OpticsError

CHANNEL = "input"
# A speaker and the room go on for this long after the last sample.
TAIL_S = 0.25
OPEN_WAIT_S = 5.0


def _sounddevice() -> Any:
    try:
        import sounddevice
    except ImportError as error:
        raise OpticsError(
            Code.E0501,
            message="The host_sound audio source needs the sounddevice package; install it with: optics setup --install host_sound",
            cause=error,
        ) from error
    except OSError as error:
        raise OpticsError(
            Code.E0501,
            message="The host_sound audio source needs the PortAudio library of the system (on Debian and Ubuntu: libportaudio2)",
            cause=error,
        ) from error
    return sounddevice


def device_id(name: str, kind: str) -> int:
    """The index of this computer's sound input or output with this name."""
    found = [(index, device["name"]) for index, device in enumerate(_sounddevice().query_devices()) if device[f"max_{kind}_channels"] > 0]
    # A system with several sound APIs lists one device one time for each, and the library refuses a name that is there two times.
    for index, known in found:
        if known == name:
            return index
    names = ", ".join(dict.fromkeys(known for _, known in found)) or "none"
    raise OpticsError(Code.E0501, message=f"This computer has no sound {kind} named '{name}'; its {kind}s are: {names}")


class HostSound(AudioSourceInterface):
    NAME = "host_sound"
    ACCEPTS_ANY_DRIVER = True
    HEARS_ITSELF = True

    def __init__(self, driver: Any = None, config: Optional[dict] = None) -> None:
        capabilities = (config or {}).get("capabilities") or {}
        self._input: Optional[str] = capabilities.get("input")
        self._output: Optional[str] = capabilities.get("output")
        self._stream: Any = None
        if self._input is None and self._output is None:
            raise OpticsError(
                Code.E0501,
                message="host_sound needs capabilities.input to record, capabilities.output to play, or both",
            )
        self._ids = {kind: device_id(name, kind) for name, kind in ((self._input, "input"), (self._output, "output")) if name is not None}

    def _open_error(self, outcome: Any) -> NoReturn:
        if outcome is None:
            raise OpticsError(
                Code.E0501,
                message=f"The sound input '{self._input}' did not open in {OPEN_WAIT_S:g} s",
                hint="Allow the microphone for the program that runs Optics, in the system's privacy settings.",
            )
        raise OpticsError(Code.E0501, message=f"The sound input '{self._input}' did not open", cause=outcome) from outcome

    def _started(self, sounddevice: Any, heard: Any, on_finished: Any) -> Any:
        # A microphone that is unplugged ends the stream; without finished_callback the missing sound would count as silence.
        stream = sounddevice.InputStream(device=self._ids["input"], channels=1, dtype="float32", callback=heard,
                                         finished_callback=on_finished)
        self._rate = round(stream.samplerate)
        try:
            stream.start()
        except sounddevice.PortAudioError:
            stream.close()
            raise
        return stream

    def listen(self, sink: AudioSink) -> None:
        if self._input is None:
            raise NotImplementedError("host_sound has no capabilities.input, so it does not record")
        sounddevice = _sounddevice()
        self._lost = 0
        lock = threading.Lock()
        state: dict[str, Any] = {"gave_up": False, "finished": False, "outcome": None}

        def on_finished() -> None:
            with lock:
                state["finished"] = True
                if not state["gave_up"]:
                    sink.link(CHANNEL, False, time.monotonic())

        def heard(block: Any, _frames: int, _time: Any, status: Any) -> None:
            if state["gave_up"]:
                return
            self._lost += bool(status.input_overflow)
            sink.sound(block[:, 0].copy(), self._rate, CHANNEL, time.monotonic(), self._lost)

        def open_input() -> None:
            try:
                stream = self._started(sounddevice, heard, on_finished)
            except sounddevice.PortAudioError as error:
                with lock:
                    state["outcome"] = error
                return
            with lock:
                if not state["gave_up"]:
                    state["outcome"] = stream
                    return
            stream.close()

        # The system can hold the open until a person answers its microphone prompt, and a session has no person.
        opening = threading.Thread(target=open_input, name="host-sound-open", daemon=True)
        opening.start()
        opening.join(OPEN_WAIT_S)
        with lock:
            outcome = state["outcome"]
            if outcome is None:
                state["gave_up"] = True
            elif not isinstance(outcome, Exception):
                self._stream = outcome
                if not state["finished"]:
                    sink.link(CHANNEL, True, time.monotonic())
        if self._stream is None:
            self._open_error(outcome)

    def play(self, samples: np.ndarray, rate: int) -> None:
        if self._output is None:
            raise NotImplementedError("host_sound has no capabilities.output, so it does not play")
        sounddevice = _sounddevice()
        try:
            sounddevice.play(samples, rate, device=self._ids["output"], blocking=True)
        except sounddevice.PortAudioError as error:
            raise OpticsError(Code.E0401, message=f"The sound output '{self._output}' did not play", cause=error) from error
        time.sleep(TAIL_S)

    def close(self) -> None:
        if self._stream is not None:
            self._stream.close()
            self._stream = None
