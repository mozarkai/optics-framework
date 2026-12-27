"""Find a known sound in a recording, and measure how loud a recording is."""
import numpy as np

FRAME_S = 0.032
HOP_S = 0.016
BANDS = 32
LOW_HZ = 150.0
SILENCE_DBFS = -50.0
LEVEL_BLOCK_S = 0.1
COMPRESS = 0.15
_FLOOR = 1e-9


def levels_dbfs(samples: np.ndarray, rate: int, block_s: float = LEVEL_BLOCK_S) -> np.ndarray:
    """The level of each whole block of ``block_s`` seconds, in dB below full scale."""
    size = max(1, round(block_s * rate))
    blocks = samples[: len(samples) // size * size].reshape(-1, size)
    return 10 * np.log10(np.mean(np.square(blocks, dtype=np.float64), axis=1) + _FLOOR**2)


def _picture(samples: np.ndarray, rate: int) -> np.ndarray:
    """The sound as a picture: a row for each frame, a column for each frequency band, compressed loudness as the value."""
    size, hop = round(FRAME_S * rate), round(HOP_S * rate)
    if len(samples) < size:
        return np.zeros((0, BANDS))
    frames = np.lib.stride_tricks.sliding_window_view(samples, size)[::hop]
    power = np.abs(np.fft.rfft(frames * np.hanning(size), axis=1)) ** 2
    edges = np.geomspace(LOW_HZ, rate / 2, BANDS + 1) * size / rate
    steps = np.arange(BANDS + 1)
    # Each band keeps one bin or more: narrow bands at the low end move up, and those at the top move down.
    cuts = np.maximum.accumulate(np.maximum(np.round(edges).astype(int), steps + 1))
    cuts = np.minimum(cuts, power.shape[1] - (BANDS - steps))
    sums = np.concatenate([np.zeros((len(power), 1)), np.cumsum(power, axis=1)], axis=1)
    return (sums[:, cuts[1:]] - sums[:, cuts[:-1]]) ** COMPRESS


def find(reference: np.ndarray, recording: np.ndarray, rate: int, quiet_dbfs: float = SILENCE_DBFS) -> tuple[float, float]:
    """Where ``reference`` fits ``recording`` best: a score from 0 to 1 and the offset in seconds.

    The score is the correlation of the two pictures with the mean of each taken out, so a louder or softer
    copy of the reference scores the same, and a steady sound under it costs little. A part of the recording
    at or below ``quiet_dbfs`` scores 0: the shape of a sound that nobody can hear is not that sound."""
    wanted, heard = _picture(reference, rate), _picture(recording, rate)
    span = len(wanted)
    if not span or len(heard) < span:
        return 0.0, 0.0
    wanted = wanted - wanted.mean()
    size = len(heard) + span
    product = np.fft.irfft(np.fft.rfft(heard, size, axis=0) * np.conj(np.fft.rfft(wanted, size, axis=0)), size, axis=0)
    fit = product[: len(heard) - span + 1].sum(axis=1)
    total = np.concatenate([[0.0], np.cumsum(heard.sum(axis=1))])
    squares = np.concatenate([[0.0], np.cumsum(np.square(heard).sum(axis=1))])
    spread = (squares[span:] - squares[:-span]) - (total[span:] - total[:-span]) ** 2 / (span * BANDS)
    norms = np.sqrt(np.maximum(spread, 0.0) * np.square(wanted).sum())
    scores = np.where(norms > _FLOOR, fit / np.maximum(norms, _FLOOR), 0.0)
    energy = np.concatenate([[0.0], np.cumsum(np.square(recording, dtype=np.float64))])
    window = min(len(reference), len(recording))
    starts = np.minimum(np.arange(len(scores)) * round(HOP_S * rate), len(recording) - window)
    level = 10 * np.log10((energy[starts + window] - energy[starts]) / window + _FLOOR**2)
    scores = np.where(level > quiet_dbfs, scores, 0.0)
    best = int(np.argmax(scores))
    return float(np.clip(scores[best], 0.0, 1.0)), best * HOP_S
