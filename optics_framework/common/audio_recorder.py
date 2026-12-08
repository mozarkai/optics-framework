"""One device's sound for the length of a session, on the host's clock, with the time it could not hear kept apart from silence."""
import io
import threading
import time
import wave
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

import numpy as np

from optics_framework.common.audio_interface import AudioSourceInterface, CannotPlay
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger

# A block that arrives this far from where its segment ends starts a new segment.
JOIN_S = 0.25
# Sound reaches the host this long after the device makes it, so a judgement of "now" waits for it.
LAG_S = 0.5
SPEECH_RATE = 16000


@dataclass
class _Segment:
    start: float
    rate: int
    channel: str
    blocks: deque[np.ndarray] = field(default_factory=deque)
    count: int = 0

    @property
    def end(self) -> float:
        return self.start + self.count / self.rate

    def add(self, samples: np.ndarray) -> None:
        self.blocks.append(samples)
        self.count += len(samples)

    def drop_before(self, at: float) -> None:
        while self.blocks and self.start + len(self.blocks[0]) / self.rate <= at:
            block = self.blocks.popleft()
            self.start += len(block) / self.rate
            self.count -= len(block)


@dataclass(frozen=True)
class Clip:
    """The sound of ``[start, start + len(samples) / rate]``; ``gaps`` are the parts of it the source could not hear."""

    samples: np.ndarray
    rate: int
    start: float
    gaps: tuple[tuple[float, float], ...] = ()
    cut: bool = False

    @property
    def end(self) -> float:
        return self.start + len(self.samples) / self.rate

    def wav(self) -> bytes:
        out = io.BytesIO()
        with wave.open(out, "wb") as file:
            file.setnchannels(1)
            file.setsampwidth(2)
            file.setframerate(self.rate)
            file.writeframes((np.clip(self.samples, -1, 1) * 32767).astype("<i2").tobytes())
        return out.getvalue()


class Recorder:
    """Keeps the last ``buffer_s`` seconds that its source sent. It is the source's ``AudioSink``."""

    def __init__(self, buffer_s: float = 120, clock: Callable[[], float] = time.monotonic) -> None:
        self.buffer_s = buffer_s
        self.clock = clock
        self._lock = threading.Lock()
        self._segments: deque[_Segment] = deque()
        self._links: dict[str, bool] = {}
        self._deaf_since: float | None = clock()
        self._gaps: deque[tuple[float, float]] = deque()
        self._lost = 0
        self._own: deque[tuple[float, float]] = deque()
        self._last_sound = self._deaf_since
        self.started = self._deaf_since

    def sound(self, samples: np.ndarray, rate: int, channel: str, at: float, lost: int = 0) -> None:
        if not len(samples):
            return
        with self._lock:
            if lost > self._lost:
                self._gaps.append((self._last_sound, at))
            self._lost = max(self._lost, lost)
            self._last_sound = at
            begin = at - len(samples) / rate
            last = self._segments[-1] if self._segments else None
            if last is None or (last.rate, last.channel) != (rate, channel) or abs(last.end - begin) > JOIN_S:
                last = _Segment(max(begin, last.end if last else begin), rate, channel)
                self._segments.append(last)
            last.add(np.asarray(samples, dtype=np.float32))
            self._forget(at - self.buffer_s)

    def link(self, channel: str, up: bool, at: float) -> None:
        with self._lock:
            self._links[channel] = up
            hears = any(self._links.values())
            if hears and self._deaf_since is not None:
                self._gaps.append((self._deaf_since, at))
                self._deaf_since = None
            elif not hears and self._deaf_since is None:
                self._deaf_since = at

    def own_speech(self, start: float, end: float) -> None:
        """The run itself played from ``start`` to ``end`` and the source heard it, so no judgement hears that range."""
        with self._lock:
            self._own.append((start, end))

    def _forget(self, before: float) -> None:
        while self._segments and self._segments[0].end <= before:
            self._segments.popleft()
        if self._segments:
            self._segments[0].drop_before(before)
        while self._gaps and self._gaps[0][1] <= before:
            self._gaps.popleft()
        while self._own and self._own[0][1] <= before:
            self._own.popleft()

    def clip(self, start: float, end: float, rate: int | None = None) -> Clip:
        """The sound from ``start`` to ``end`` as one clip at ``rate`` (the rate of the newest sound when not given)."""
        with self._lock:
            oldest = max(self.started, self.clock() - self.buffer_s)
            cut = start < oldest
            start = max(start, oldest)
            parts = [(s.start, s.rate, np.concatenate(s.blocks)) for s in self._segments if s.end > start and s.start < end and s.blocks]
            gaps = [*self._gaps, *([(self._deaf_since, end)] if self._deaf_since is not None else [])]
            own = list(self._own)
        rate = rate or (parts[-1][1] if parts else SPEECH_RATE)
        out = np.zeros(max(0, round((end - start) * rate)), dtype=np.float32)
        for at, source_rate, samples in parts:
            _paste(out, at_rate(samples, source_rate, rate), round((at - start) * rate))
        for begin, finish in own:
            out[max(0, round((begin - start) * rate)):max(0, round((finish - start) * rate))] = 0
        inside = tuple((max(a, start), min(b, end)) for a, b in gaps if b > start and a < end)
        return Clip(out, rate, start, inside, cut)


def at_rate(samples: np.ndarray, source_rate: int, rate: int) -> np.ndarray:
    if source_rate == rate or not len(samples):
        return samples
    count = round(len(samples) * rate / source_rate)
    return np.interp(np.arange(count) * (source_rate / rate), np.arange(len(samples)), samples).astype(np.float32)


def _paste(out: np.ndarray, samples: np.ndarray, at: int) -> None:
    skip = max(0, -at)
    at = max(0, at)
    take = min(len(samples) - skip, len(out) - at)
    if take > 0:
        out[at:at + take] += samples[skip:skip + take]


class Timeline:
    """When the run last acted on a device, so a step that listens knows where its sound starts."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._acted: tuple[str | None, float] | None = None
        self._spoke: tuple[str | None, object, float] | None = None

    def acted(self, test_case: str | None) -> None:
        self._acted = (test_case, self.clock())

    def spoke(self, test_case: str | None, device: object) -> None:
        """The run's speech to ``device`` ends now, so the reply of that device starts here."""
        self._spoke = (test_case, device, self.clock())

    def since(self, test_case: str | None, device: object = None) -> float | None:
        """Where the sound to judge starts: the end of the speech to ``device`` when that was the last action, else the start of the last acting step of ``test_case``; None when it has none yet."""
        acted = self._acted[1] if self._acted and self._acted[0] == test_case else None
        if self._spoke and self._spoke[:2] == (test_case, device) and (acted is None or acted <= self._spoke[2]):
            return self._spoke[2]
        return acted


class SessionAudio:
    """The sources of one device and the recorder that the first of them that can record fills."""

    def __init__(self, sources: list[AudioSourceInterface], recorder: Recorder) -> None:
        self.sources = sources
        self.recorder = recorder
        self.recording: AudioSourceInterface | None = None

    def start(self) -> None:
        """Start to record, once. A source that cannot record leaves the work to the next one; with none, the device only plays."""
        if self.recording is not None:
            return
        for source in self.sources:
            try:
                source.listen(self.recorder)
            except NotImplementedError:
                continue
            self.recording = source
            return

    def play(self, samples: np.ndarray, rate: int, source: str = "") -> str:
        """Play into the device through the first source that can (only ``source`` when it is given), and return its name."""
        refused = []
        for candidate in self.sources:
            if source and candidate.NAME != source:
                continue
            began = self.recorder.clock()
            try:
                candidate.play(samples, rate)
            except (NotImplementedError, CannotPlay) as error:
                refused.append(f"{candidate.NAME}: {error}")
                continue
            if candidate is self.recording and candidate.HEARS_ITSELF:
                self.recorder.own_speech(began, self.recorder.clock() + LAG_S)
            return candidate.NAME
        raise OpticsError(
            Code.E0109,
            message="No audio source can play into this device" + (f" ({'; '.join(refused)})" if refused else f": it has no source named '{source}'"),
        )

    def close(self) -> None:
        for source in self.sources:
            try:
                source.close()
            except Exception as error:  # noqa: BLE001 - one source that fails to close must not keep the next one open
                internal_logger.warning("Failed to close the audio source %s: %s", source.NAME, error)
