"""Compare pre-step observations and device assignments for a case with mixed results."""

from collections import Counter
from dataclasses import dataclass, replace
from functools import cache
from math import ceil, comb, floor
from statistics import median
from typing import Any


@dataclass(frozen=True)
class Comparison:
    kind: str
    summary: str
    values: dict[str, Any]
    p_value: float
    at_split: bool
    path: tuple | None = None


def _fisher_greater(fails: int, passes: int, other_fails: int, other_passes: int) -> float:
    """One-sided Fisher exact p-value for an excess of failures in the first row."""
    n, failures = fails + passes + other_fails + other_passes, fails + other_fails
    row = fails + passes
    upper = sum(comb(failures, count) * comb(n - failures, row - count)
                for count in range(fails, min(row, failures) + 1))
    return upper / comb(n, row)


@cache
def _rank_shift_counts(total: int, group: int) -> list[int]:
    """How many ways ``group`` of ``total`` distinct values give each Mann-Whitney U: the Gaussian binomial coefficient."""
    counts = [1]
    for step in range(1, group + 1):
        shift = total - group + step
        counts = counts + [0] * shift
        for value in range(len(counts) - 1, shift - 1, -1):
            counts[value] -= counts[value - shift]
        for value in range(step, len(counts)):
            counts[value] += counts[value - step]
        del counts[-step:]
    return counts


def _mann_whitney(passed: list[float], failed: list[float]) -> float:
    """Two-sided exact Mann-Whitney p-value; a tie counts half a pair and widens both tails, so ties only make it larger."""
    u = sum((one < other) + 0.5 * (one == other) for one in passed for other in failed)
    small = min(len(passed), len(failed))
    counts = _rank_shift_counts(len(passed) + len(failed), small)
    lower, upper = sum(counts[:ceil(u) + 1]), sum(counts[floor(u):])
    return min(1.0, 2 * min(lower, upper) / comb(len(passed) + len(failed), small))


def _state_partition(passed: list[str], failed: list[str]) -> float:
    frequencies = Counter(passed + failed)
    if min(frequencies.values()) < 2 or not set(passed).isdisjoint(failed):
        return 1.0
    # ways[total]: how many sets of whole fingerprint groups hold ``total`` attempts. Walking totals downward uses
    # each group at most once.
    ways = [1] + [0] * len(failed)
    for frequency in frequencies.values():
        for total in range(len(failed), frequency - 1, -1):
            ways[total] += ways[total - frequency]
    return ways[len(failed)] / comb(len(passed) + len(failed), len(failed))


def _pending(observations: list[dict]) -> list[int] | None:
    counts = [obs and obs.get('pending_requests') for obs in observations]
    if any(count is None for count in counts):
        return None
    return [sum(count.get(kind, 0) for kind in ('document', 'fetch', 'xhr')) for count in counts]


def _network(pending: list[int], pass_count: int, at_split: bool) -> Comparison:
    passed = sum(value > 0 for value in pending[:pass_count])
    failed = sum(value > 0 for value in pending[pass_count:])
    fail_count = len(pending) - pass_count
    p_value = _fisher_greater(failed, passed, fail_count - failed, pass_count - passed)
    return Comparison('network', f'{failed}/{fail_count} failures and {passed}/{pass_count} passes had a request open',
                      {'passed_with_open_requests': passed, 'passed': pass_count,
                       'failed_with_open_requests': failed, 'failed': fail_count}, p_value, at_split)


def _state(observations: list[dict], pass_count: int, at_split: bool) -> Comparison | None:
    if any(obs is None or not obs.get('fingerprint') for obs in observations):
        return None
    if len({obs['source_kind'] for obs in observations}) != 1:
        return None
    passed = [obs['fingerprint'] for obs in observations[:pass_count]]
    failed = [obs['fingerprint'] for obs in observations[pass_count:]]
    shared = len(set(passed).intersection(failed))
    summary = (f'passes started from {len(set(passed))} screen(s) and failures from {len(set(failed))}, '
               f'{shared} in common')
    return Comparison('screen_state', summary,
                      {'passing_fingerprints': dict(Counter(passed)), 'failing_fingerprints': dict(Counter(failed)),
                       'source_kind': observations[0]['source_kind']}, _state_partition(passed, failed), at_split)


def _timing(rows: list[dict], pass_count: int, at_split: bool) -> Comparison | None:
    durations = [row.get('elapsed') for row in rows]
    signatures = {(row['status'], row.get('code')) for row in rows}
    if len(signatures) != 1 or any(elapsed is None for elapsed in durations):
        return None
    passed, failed = durations[:pass_count], durations[pass_count:]
    p_value = _mann_whitney(passed, failed)
    passing, failing = median(passed), median(failed)
    return Comparison('timing', f'{passing * 1000:.0f} ms median for passes and {failing * 1000:.0f} ms for failures',
                      {'passing_median_s': passing, 'failing_median_s': failing,
                       'passing_range_s': [min(passed), max(passed)], 'failing_range_s': [min(failed), max(failed)]}, p_value, at_split)


def _devices(assigned: list[str | None], pass_count: int):
    if None in assigned or len(set(assigned)) < 2:
        return
    passes = Counter(assigned[:pass_count])
    fails = Counter(assigned[pass_count:])
    fail_count = len(assigned) - pass_count
    for device in sorted(passes.keys() | fails.keys()):
        failed, passed = fails[device], passes[device]
        other_fails, other_passes = fail_count - failed, pass_count - passed
        yield Comparison('device', f'{failed}/{failed + passed} failed on {device}, {other_fails}/{other_fails + other_passes} elsewhere',
                         {'device': device, 'failed': failed, 'passed': passed,
                          'elsewhere_failed': other_fails, 'elsewhere_passed': other_passes},
                         _fisher_greater(failed, passed, other_fails, other_passes), True)


def _step_comparisons(path, rows: list[dict], passed: int, split, previous, encloses: bool):
    step = [entry['before'] for entry in rows]
    # The split and the keyword before it: what they started from or took to run can set the split off.
    observed = path in (split, previous)
    pending = _pending(step)
    if pending is not None:
        yield replace(_network(pending, passed, observed), path=path)
    state = _state(step, passed, observed)
    if state is not None:
        yield replace(state, path=path)
    timing = _timing(rows, passed, path == previous or (path == split and not encloses))
    if timing is not None:
        yield replace(timing, path=path)


def compare(assigned: list[str | None], passed: int, matched: dict, split, previous, *, encloses: bool = False,
            ) -> tuple[list[dict], list[dict], int]:
    """Return named causes, the measurements at the split, and the case-wide Holm family size."""
    candidates = list(_devices(assigned, passed))
    for path, rows in matched.items():
        candidates.extend(_step_comparisons(path, rows, passed, split, previous, encloses))
    candidates.sort(key=lambda test: test.p_value)
    comparisons = []
    adjusted = 0.0
    for remaining, test in zip(range(len(candidates), 0, -1), candidates, strict=True):
        adjusted = max(adjusted, min(1.0, remaining * test.p_value))
        if test.at_split:
            item = {'kind': test.kind, 'summary': test.summary, **test.values, 'p_value': test.p_value,
                    'adjusted_p_value': adjusted}
            if test.path:
                item['path'] = [part._asdict() for part in test.path]
            comparisons.append((test.path != previous, item))
    # A difference in the keyword before the split can be what set it off; the split step's own can only follow from it.
    causes: dict[str, dict] = {}
    for _, item in sorted(comparisons, key=lambda entry: entry[0]):
        if item['adjusted_p_value'] <= 0.05:
            causes.setdefault(item['kind'], item)
    return list(causes.values()), [item for _, item in comparisons], len(candidates)
