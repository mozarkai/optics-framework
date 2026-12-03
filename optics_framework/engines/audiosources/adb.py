import io
import math
import shutil
import subprocess  # nosec B404
import wave
from typing import Any, List, Optional

from optics_framework.common.audio_interface import AudioClip, AudioSourceInterface
from optics_framework.common.error import Code, OpticsError


def _raw_pcm_to_wav(pcm: bytes, sample_rate: int, channels: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return buf.getvalue()


class AdbAudioSource(AudioSourceInterface):
    """Captures Android device audio over ADB (Android 11+ playback/mic capture via ``cmd`` or ``tinycap``)."""

    def __init__(self, config: Optional[dict[str, Any]] = None) -> None:
        config = config or {}
        caps: dict[str, Any] = config.get("capabilities") or {}
        self.udid: Optional[str] = caps.get("udid")
        self.sample_rate = int(caps.get("sample_rate", 16000))
        self.channels = int(caps.get("channels", 1))
        if self.sample_rate <= 0:
            raise OpticsError(
                Code.E0501,
                message=f"ADB audio sample_rate must be positive, got {self.sample_rate}.",
            )
        if self.channels <= 0:
            raise OpticsError(
                Code.E0501,
                message=f"ADB audio channels must be positive, got {self.channels}.",
            )
        self.adb_path: str = str(caps.get("adb_path") or shutil.which("adb") or "adb")

    def _base_cmd(self) -> List[str]:
        cmd = [self.adb_path]
        if self.udid:
            cmd.extend(["-s", self.udid])
        return cmd

    def capture(self, duration_s: float = 5.0) -> AudioClip:
        if not math.isfinite(duration_s) or duration_s <= 0:
            raise OpticsError(
                Code.E0403,
                message=f"Audio capture duration must be a finite positive number, got {duration_s!r}.",
            )
        # Capture raw PCM via `adb exec-out` using `tinycap` or `cmd audio` fallback.
        # Kept bounded by timeout = duration_s + 5s so a hung adb call never stalls the run.
        seconds = max(1, int(round(duration_s)))
        remote_cmd = (
            f"timeout {seconds} tinycap /proc/self/fd/1 -r {self.sample_rate} -c {self.channels} -b 16 2>/dev/null"
        )
        cmd = [*self._base_cmd(), "exec-out", "sh", "-c", remote_cmd]
        try:
            proc = subprocess.run(  # nosec B603
                cmd,
                capture_output=True,
                timeout=duration_s + 5.0,
                check=False,
            )
        except FileNotFoundError as exc:
            raise OpticsError(
                Code.E0601,
                message=f"ADB executable not found at '{self.adb_path}'.",
                cause=exc,
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise OpticsError(
                Code.E0601,
                message=f"ADB audio capture timed out after {duration_s + 5.0:.1f}s.",
                cause=exc,
            ) from exc

        if proc.returncode not in (0, 124) or not proc.stdout:
            stderr = proc.stderr.decode("utf-8", errors="replace").strip()
            raise OpticsError(
                Code.E0601,
                message=f"ADB audio capture returned no audio data (exit {proc.returncode}): {stderr or 'no stderr'}",
            )
        if proc.stdout[:4] == b"RIFF" and proc.stdout[8:12] == b"WAVE":
            try:
                with wave.open(io.BytesIO(proc.stdout), "rb") as wf:
                    if wf.getnframes() <= 0:
                        raise OpticsError(Code.E0601, message="ADB audio capture returned an empty WAV stream.")
            except wave.Error as exc:
                raise OpticsError(
                    Code.E0601,
                    message="ADB audio capture returned an invalid WAV stream.",
                    cause=exc,
                ) from exc
            wav_bytes = proc.stdout
        else:
            wav_bytes = _raw_pcm_to_wav(proc.stdout, self.sample_rate, self.channels)
        return AudioClip(
            data=wav_bytes,
            sample_rate=self.sample_rate,
            channels=self.channels,
            duration_s=duration_s,
            source="adb",
        )
