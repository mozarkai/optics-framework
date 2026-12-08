"""Keywords that listen to the device: a known sound, and silence."""
import os
import time
import wave
from datetime import datetime
from typing import Optional

import numpy as np

from optics_framework.common import sound_match, test_context
from optics_framework.common.audio_recorder import LAG_S, Clip, SessionAudio, at_rate
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import execution_logger, internal_logger
from optics_framework.common.optics_builder import OpticsBuilder

POLL_S = 0.25
REFERENCE_S = (0.2, 30.0)


def _number(value: str | float, name: str, least: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = least - 1
    if number < least:
        raise OpticsError(Code.E0403, message=f"{name} must be a number of at least {least:g}, and it is '{value}'")
    return number


def _read_wav(path: str) -> tuple[np.ndarray, int]:
    try:
        with wave.open(path, "rb") as file:
            width, channels, rate = file.getsampwidth(), file.getnchannels(), file.getframerate()
            data = file.readframes(file.getnframes())
    except (OSError, wave.Error, EOFError) as error:
        raise OpticsError(Code.E0501, message=f"'{os.path.basename(path)}' is not a WAV file that can be read", cause=error) from error
    if width != 2:
        raise OpticsError(Code.E0501, message=f"'{os.path.basename(path)}' must be a 16-bit WAV file")
    return np.frombuffer(data, dtype="<i2").reshape(-1, channels).mean(axis=1).astype(np.float32) / 32768, rate


class AudioKeyword:
    """Listens to the device through the session's audio source."""

    def __init__(self, builder: OpticsBuilder):
        self.session = builder.session
        self._audio: Optional[SessionAudio] = getattr(self.session, "audio", None)
        if self._audio is not None:
            self._audio.start()

    def _recording(self, source: str) -> SessionAudio:
        if self._audio is None or self._audio.recording is None:
            raise OpticsError(
                Code.E0501,
                message="This device has no audio source that records; add one to audio_sources in config.yaml",
            )
        if source and source != self._audio.recording.NAME:
            raise OpticsError(
                Code.E0501,
                message=f"The audio source '{source}' does not record this device; '{self._audio.recording.NAME}' does",
            )
        return self._audio

    def _window_start(self, audio: SessionAudio, last: str) -> float:
        recorder = audio.recorder
        if last:
            seconds = _number(last, "last")
            if seconds > recorder.buffer_s:
                raise OpticsError(
                    Code.E0403,
                    message=f"last={seconds:g} is more than the {recorder.buffer_s:g} seconds that audio_buffer_s keeps",
                )
            return recorder.clock() - seconds
        acted = self.session.group.timeline.since(test_context.current_test_case.get())
        return acted if acted is not None else recorder.started

    def _reference(self, sound: str) -> tuple[np.ndarray, int]:
        path = self.session._template_resolver.get_template_path(sound)
        if path is None and sound.startswith(("./", "../")) and self.session.config.project_path:
            if self.session.config.remote_caller:
                raise OpticsError(Code.E0501, message="A remote session cannot read a sound file from the server's disk")
            path = os.path.join(self.session.config.project_path, sound)
        if path is None or not os.path.isfile(path):
            raise OpticsError(Code.E0501, message=f"The sound file '{sound}' is not in the project")
        samples, rate = _read_wav(path)
        seconds = len(samples) / rate
        if not REFERENCE_S[0] <= seconds <= REFERENCE_S[1]:
            raise OpticsError(
                Code.E0403,
                message=f"'{sound}' is {seconds:.2f} s long; a sound to match is from {REFERENCE_S[0]:g} to {REFERENCE_S[1]:g} s",
            )
        return samples, rate

    def _save(self, clip: Clip, keyword: str) -> None:
        folder = self.session.config.capture_dir
        if folder is None or not len(clip.samples):
            return
        name = f"{datetime.now().strftime('%Y-%m-%d_%H-%M-%S-%f')}-{keyword}.wav"
        try:
            with wave.open(os.path.join(folder, name), "wb") as file:
                file.setnchannels(1)
                file.setsampwidth(2)
                file.setframerate(clip.rate)
                file.writeframes((np.clip(clip.samples, -1, 1) * 32767).astype("<i2").tobytes())
        except OSError as error:
            internal_logger.debug("Could not write %s: %s", name, error)
            return
        execution_logger.info(f"Saved the sound that the step judged: {name}")

    def assert_sound(self, sound: str, threshold: str = "0.6", timeout: str = "15", last: str = "", source: str = "") -> None:
        """
        Passes when the known sound is in what the device played since the last action.

        :param sound: A WAV file of the project, from 0.2 to 30 seconds: a chime, a ringtone, a jingle.
        :param threshold: The lowest score, from 0 to 1, that counts as the same sound.
        :param timeout: The seconds to go on listening.
        :param last: Listen to the last N seconds, not from the last action.
        :param source: The audio source to use, when the device has several.
        """
        audio = self._recording(source)
        need, wait = _number(threshold, "threshold"), _number(timeout, "timeout")
        reference, rate = self._reference(sound)
        start = self._window_start(audio, last)
        recorder = audio.recorder
        deadline = recorder.clock() + wait
        best = 0.0
        while True:
            clip = recorder.clip(start, recorder.clock())
            score, offset = sound_match.find(at_rate(reference, rate, clip.rate), clip.samples, clip.rate)
            best = max(best, score)
            if score >= need:
                execution_logger.info(f"Heard '{sound}' {offset:.1f} s into the {len(clip.samples) / clip.rate:.1f} s window, score {score:.2f}")
                self._save(clip, "assert_sound")
                return
            if recorder.clock() >= deadline:
                break
            time.sleep(POLL_S)
        self._save(clip, "assert_sound")
        if clip.gaps and sum(end - begin for begin, end in clip.gaps) >= clip.end - clip.start - POLL_S:
            raise OpticsError(Code.E0109, message=f"'{sound}' cannot be judged: no sound link was up while the step listened")
        raise OpticsError(
            Code.E0207,
            message=f"'{sound}' was not heard in {clip.end - clip.start:.1f} s of sound: the best score is {best:.2f}, and it needs {need:g}",
        )

    def assert_silence(self, duration: str = "2", timeout: str = "15", source: str = "") -> None:
        """
        Passes when the device becomes silent, and stays silent, after this step starts.

        :param duration: The seconds of silence that are necessary.
        :param timeout: The seconds to wait for that silence.
        :param source: The audio source to use, when the device has several.
        """
        audio = self._recording(source)
        quiet, wait = _number(duration, "duration", 0.2), _number(timeout, "timeout")
        if quiet > wait:
            raise OpticsError(Code.E0403, message=f"duration={quiet:g} is longer than timeout={wait:g}")
        recorder = audio.recorder
        start = recorder.clock()
        need = round(quiet / sound_match.LEVEL_BLOCK_S)
        while True:
            now = recorder.clock()
            clip = recorder.clip(start, now - LAG_S)
            if clip.gaps:
                self._save(clip, "assert_silence")
                raise OpticsError(Code.E0109, message="Silence cannot be judged: the sound link dropped, or sound was lost, while the step listened")
            loud = sound_match.levels_dbfs(clip.samples, clip.rate) > sound_match.SILENCE_DBFS
            still = len(loud) - (np.flatnonzero(loud)[-1] + 1 if loud.any() else 0)
            if still >= need:
                execution_logger.info(f"The device was silent for {still * sound_match.LEVEL_BLOCK_S:.1f} s")
                self._save(clip, "assert_silence")
                return
            if now >= start + wait + LAG_S:
                break
            time.sleep(POLL_S)
        self._save(clip, "assert_silence")
        raise OpticsError(
            Code.E0207,
            message=f"The device was not silent for {quiet:g} s in {wait:g} s; the last sound was {still * sound_match.LEVEL_BLOCK_S:.1f} s before the end",
        )
