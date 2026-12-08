"""Keywords that listen to the device and speak to it: a known sound, silence, and words."""
import os
import time
import wave
from datetime import datetime
from collections.abc import Callable
from typing import Optional

import numpy as np

from optics_framework.common import sound_match, speech_match, test_context
from optics_framework.common.audio_recorder import LAG_S, SPEECH_RATE, Clip, SessionAudio, at_rate
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import execution_logger, internal_logger
from optics_framework.common.factories import SpeechToTextFactory, TextToSpeechFactory
from optics_framework.common.optics_builder import OpticsBuilder
from optics_framework.common.speech_interface import SpeechToTextInterface, TextToSpeechInterface
from optics_framework.common.strategies import checked_rule

POLL_S = 0.25
REFERENCE_S = (0.2, 30.0)
# A speaker makes a pause this long between sentences, so a longer one is the end of what it says.
PAUSE_S = 0.8
REPLY_END_S = 1.5
DEFAULT_ENGINES = {"speech_to_text": "faster_whisper", "text_to_speech": "system_voice"}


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
        self.driver = builder.get_driver()
        self._audio: Optional[SessionAudio] = getattr(self.session, "audio", None)
        self._to_text: Optional[SpeechToTextInterface] = None
        self._to_speech: Optional[TextToSpeechInterface] = None
        if self._audio is not None:
            self._audio.start()

    def _engine_config(self, kind: str) -> list[dict]:
        enabled = [{name: details.model_dump()} for entry in getattr(self.session.config, kind) for name, details in entry.items() if details.enabled]
        return enabled[:1] or [{DEFAULT_ENGINES[kind]: {}}]

    def _recogniser(self) -> SpeechToTextInterface:
        if self._to_text is None:
            self._to_text = SpeechToTextFactory.get_driver(self._engine_config("speech_to_text")).instances[0]
        return self._to_text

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
        acted = self.session.group.timeline.since(test_context.current_test_case.get(), self.session)
        return acted if acted is not None else recorder.started

    def _sound_file(self, sound: str) -> tuple[np.ndarray, int]:
        path = self.session._template_resolver.get_template_path(sound)
        if path is None and sound.startswith(("./", "../")) and self.session.config.project_path:
            if self.session.config.remote_caller:
                raise OpticsError(Code.E0501, message="A remote session cannot read a sound file from the server's disk")
            path = os.path.join(self.session.config.project_path, sound)
        if path is None or not os.path.isfile(path):
            raise OpticsError(Code.E0501, message=f"The sound file '{sound}' is not in the project")
        return _read_wav(path)

    def _reference(self, sound: str) -> tuple[np.ndarray, int]:
        samples, rate = self._sound_file(sound)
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

    def speak(self, speech: str, source: str = "") -> None:
        """
        Says words to the device, or plays a recording into it, and returns when the speech ends.

        :param speech: The text to say, or a WAV file of the project.
        :param source: The audio source to play through, when the device has several.
        """
        if not speech.strip():
            raise OpticsError(Code.E0403, message="Speak needs the text to say, or a WAV file")
        if self._audio is None:
            raise OpticsError(Code.E0501, message="This device has no audio source; add one to audio_sources in config.yaml")
        if speech.lower().endswith(".wav"):
            samples, rate = self._sound_file(speech)
        else:
            if self._to_speech is None:
                self._to_speech = TextToSpeechFactory.get_driver(self._engine_config("text_to_speech")).instances[0]
            samples, rate = self._to_speech.synthesize(speech)
        played = self._audio.play(samples, rate, source)
        self.session.group.timeline.spoke(test_context.current_test_case.get(), self.session)
        execution_logger.info(f"Said {len(samples) / rate:.1f} s of speech to the device through {played}")

    def _hear(self, audio: SessionAudio, start: float, wait: float, quiet_s: float, enough: Callable[[str], bool], keyword: str) -> tuple[str, Clip]:
        """What the device says from ``start``: read at each pause of ``quiet_s`` until ``enough``, and once more when the wait ends."""
        recogniser = self._recogniser()
        recorder = audio.recorder
        deadline = recorder.clock() + wait
        heard, read_to = "", 0
        while True:
            now = recorder.clock()
            clip = recorder.clip(start, now - LAG_S, SPEECH_RATE)
            levels = sound_match.levels_dbfs(clip.samples, clip.rate)
            loud = np.flatnonzero(levels > sound_match.SILENCE_DBFS)
            spoken = int(loud[-1]) + 1 if len(loud) else 0
            paused = (len(levels) - spoken) * sound_match.LEVEL_BLOCK_S >= quiet_s
            last_look = now >= deadline + LAG_S
            if spoken > read_to and (paused or last_look):
                heard, read_to = recogniser.transcribe(clip.samples, clip.rate), spoken
                if enough(heard):
                    break
            if last_look:
                break
            time.sleep(POLL_S)
        self._save(clip, keyword)
        if not heard and clip.gaps and sum(end - begin for begin, end in clip.gaps) >= clip.end - clip.start - POLL_S:
            raise OpticsError(Code.E0109, message="Speech cannot be judged: no sound link was up while the step listened")
        return heard, clip

    def assert_speech(self, phrases: str, rule: str = "all", timeout: str = "15", last: str = "", source: str = "") -> None:
        """
        Passes when the device said the phrases since the last action.

        :param phrases: The phrases to hear, separated by "|". Case, punctuation and the form of a number do not count.
        :param rule: "all" of the phrases, or "any" of them.
        :param timeout: The seconds to go on listening.
        :param last: Listen to the last N seconds, not from the last action.
        :param source: The audio source to use, when the device has several.
        """
        audio = self._recording(source)
        wanted = [phrase.strip() for phrase in phrases.split("|") if phrase.strip()]
        if not wanted or any(phrase.lower().endswith(".wav") for phrase in wanted):
            raise OpticsError(Code.E0403, message="Assert Speech takes the words to hear", hint="Use Assert Sound for a sound file.")
        every, wait = checked_rule(rule) == "all", _number(timeout, "timeout")
        exact = self.session.config.speech_match == "exact"

        def missing(heard: str) -> list[str]:
            absent = [phrase for phrase in wanted if not speech_match.holds(heard, phrase, exact)]
            return absent if every or len(absent) == len(wanted) else []

        heard, clip = self._hear(audio, self._window_start(audio, last), wait, PAUSE_S, lambda text: not missing(text), "assert_speech")
        if not missing(heard):
            execution_logger.info(f"The device said: {heard}")
            return
        said = f"the device said: {heard}" if heard else f"the device said nothing in {clip.end - clip.start:.1f} s"
        raise OpticsError(Code.E0207, message=f"Did not hear {', '.join(repr(phrase) for phrase in missing(heard))}; {said}")

    def get_speech(self, timeout: str = "30", last: str = "", source: str = "") -> str:
        """
        Gives the words that the device said since the last action, when it stops speaking.

        :param timeout: The seconds to wait for the device to speak and stop.
        :param last: Listen to the last N seconds, not from the last action.
        :param source: The audio source to use, when the device has several.
        :return: What the device said.
        """
        audio = self._recording(source)
        heard, clip = self._hear(audio, self._window_start(audio, last), _number(timeout, "timeout"), REPLY_END_S, bool, "get_speech")
        if not heard:
            raise OpticsError(Code.E0207, message=f"The device said nothing in {clip.end - clip.start:.1f} s")
        execution_logger.info(f"The device said: {heard}")
        return heard

    def start_assistant(self) -> None:
        """Starts the device's voice assistant with the headset command, and returns when it listens."""
        self.driver.start_assistant()

    def dial(self, number: str) -> None:
        """
        Starts a call from the device with the headset command.

        :param number: The number to call: digits, with "+", "*" and "#".
        """
        self.driver.dial(number)

    def answer_call(self) -> None:
        """Answers the call that rings on the device."""
        self.driver.answer_call()

    def end_call(self) -> None:
        """Ends the device's call, or refuses the one that rings."""
        self.driver.end_call()

    def send_tones(self, digits: str) -> None:
        """
        Presses keypad keys in the device's call, for a menu that takes tones.

        :param digits: The keys: 0 to 9, "*" and "#".
        """
        self.driver.send_tones(digits)
