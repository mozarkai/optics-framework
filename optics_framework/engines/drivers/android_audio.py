import io
import os
import re
import shutil
import struct
import subprocess  # nosec B404 - runs scrcpy with arguments this module builds
import tempfile
import time
import wave
from typing import IO, Optional

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger

_START_TIMEOUT_S = 10.0
_POLL_S = 0.1
_STOP_TIMEOUT_S = 5.0
_RIFF_HEADER = 12
_CHUNK_HEADER = 8
NOT_LISTENING = "The device is not being listened to. Add a Start Listening step before this one."
# Raw WAV recording came in scrcpy 2.3, and --no-window in 2.5; before 2.5, --no-video opens no window anyway.
_MIN_VERSION = (2, 3)
_NO_WINDOW_FROM = (2, 5)
_VERSION = re.compile(r"scrcpy\s+v?(\d+)\.(\d+)")
_NEEDS_SCRCPY = (
    f"Listening to an Android device needs scrcpy {_MIN_VERSION[0]}.{_MIN_VERSION[1]} or later on the test machine: "
    "https://github.com/Genymobile/scrcpy"
)


def recording_options(version_output: str) -> list[str]:
    """The scrcpy options that record only the device's audio as WAV, for the scrcpy whose ``--version`` printed
    ``version_output``; a version that cannot be read is taken as a current one."""
    found = _VERSION.search(version_output)
    version = (int(found[1]), int(found[2])) if found else None
    if version is not None and version < _MIN_VERSION:
        raise OpticsError(Code.E0501, message=f"scrcpy {version[0]}.{version[1]} cannot record WAV. {_NEEDS_SCRCPY}")
    window = ["--no-window"] if version is None or version >= _NO_WINDOW_FROM else []
    return ["--no-video", *window, "--no-control", "--no-audio-playback", "--audio-codec=raw", "--record-format=wav"]


def _version_of(program: str) -> str:
    try:
        return subprocess.run(  # nosec B603 - the program is found on PATH and the argument is fixed
            [program, "--version"], capture_output=True, text=True, timeout=_STOP_TIMEOUT_S, check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError) as e:
        internal_logger.debug(f"Could not read the scrcpy version: {e}")
        return ""


def pcm_as_wav(recording: bytes) -> bytes:
    """A WAV file of the samples in ``recording``, a WAV file that may still be being written.

    A recorder that has not stopped has not yet written the sizes in the header, and its last
    sample may be cut, so the sizes are taken from the bytes there are.
    """
    if len(recording) < _RIFF_HEADER or recording[:4] != b"RIFF" or recording[8:12] != b"WAVE":
        return b""
    offset, fmt = _RIFF_HEADER, None
    while offset + _CHUNK_HEADER <= len(recording):
        chunk_id = recording[offset:offset + 4]
        size = struct.unpack("<I", recording[offset + 4:offset + _CHUNK_HEADER])[0]
        body = offset + _CHUNK_HEADER
        if chunk_id == b"fmt " and body + 16 <= len(recording):
            fmt = struct.unpack("<HHIIHH", recording[body:body + 16])
        elif chunk_id == b"data" and fmt is not None:
            _, channels, rate, _, block_align, bits = fmt
            samples = recording[body:]
            samples = samples[:len(samples) - len(samples) % block_align]
            out = io.BytesIO()
            with wave.open(out, "wb") as wav:
                wav.setnchannels(channels)
                wav.setsampwidth(bits // 8)
                wav.setframerate(rate)
                wav.writeframes(samples)
            return out.getvalue()
        offset = body + size + size % 2
    return b""


class ScrcpyAudio:
    """What an Android device plays, recorded on the test machine by scrcpy (Android 11 or later).

    scrcpy captures the device's audio output without a microphone, so nothing around the
    device is recorded. An app that opts out of audio capture is recorded as silence.
    """

    def __init__(self, serial: Optional[str], executable: str = "scrcpy"):
        self.serial = serial
        self.executable = executable
        self._process: Optional[subprocess.Popen] = None
        self._folder: Optional[str] = None
        self._errors: Optional[IO[bytes]] = None

    @property
    def _path(self) -> str:
        return os.path.join(self._folder or "", "device.wav")

    def start(self) -> None:
        """Start a new recording, ending the one in progress."""
        self.stop()
        program = shutil.which(self.executable)
        if program is None:
            raise OpticsError(
                Code.E0501,
                message=f"'{self.executable}' was not found. {_NEEDS_SCRCPY}",
            )
        options = recording_options(_version_of(program))
        self._folder = tempfile.mkdtemp(prefix="optics_audio_")
        command = [program, *options, f"--record={self._path}"]
        if self.serial:
            command.append(f"--serial={self.serial}")
        internal_logger.debug(f"Listening to the device: {' '.join(command)}")
        self._errors = tempfile.TemporaryFile()
        self._process = subprocess.Popen(  # nosec B603 - the program is found on PATH and every argument is built here
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=self._errors,
        )
        deadline = time.monotonic() + _START_TIMEOUT_S
        while not self._recording():
            if self._process.poll() is not None or time.monotonic() >= deadline:
                problem = self._last_error()
                self.stop()
                raise OpticsError(
                    Code.E0306,
                    message=f"scrcpy could not record the device's audio: {problem or 'it recorded nothing'}.",
                )
            time.sleep(_POLL_S)

    def _recording(self) -> bool:
        try:
            return os.path.getsize(self._path) > _RIFF_HEADER
        except OSError:
            return False

    def _last_error(self) -> str:
        if self._errors is None:
            return ""
        self._errors.seek(0)
        lines = [line.strip() for line in self._errors.read().decode(errors="replace").splitlines() if line.strip()]
        return lines[-1] if lines else ""

    def captured(self) -> bytes:
        """Everything the device played since ``start``, as a WAV file."""
        if self._process is None:
            raise OpticsError(Code.E0306, message=NOT_LISTENING)
        if self._process.poll() is not None:
            raise OpticsError(Code.E0306, message=f"scrcpy stopped recording the device's audio: {self._last_error() or 'no reason given'}.")
        with open(self._path, "rb") as recording:
            return pcm_as_wav(recording.read())

    def stop(self) -> None:
        """End the recording and remove it; nothing happens when none is in progress."""
        process, self._process = self._process, None
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=_STOP_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if self._errors is not None:
            self._errors.close()
            self._errors = None
        if self._folder is not None:
            shutil.rmtree(self._folder, ignore_errors=True)
            self._folder = None
