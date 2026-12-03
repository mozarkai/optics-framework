"""Find the first comparable difference between passed and failed repeat attempts."""

import json
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, NamedTuple

from optics_framework.common.error import Code


TraceRow = dict[str, Any]
_INFRASTRUCTURE_FAILURES = {Code.E0102.value, Code.E0106.value, Code.E0706.value}


class Location(NamedTuple):
    module: str
    occurrence: int
    keyword: str
    index: int


@dataclass(frozen=True)
class Step:
    path: tuple[Location, ...]
    row: TraceRow

    def observation(self, phase: str):
        return self.row.get(phase)

    def outcome(self) -> tuple[str, str | None]:
        return self.row['status'], self.row.get('code')


@dataclass(frozen=True)
class Boundary:
    step: Step
    phase: Literal['before', 'after']

    def identity(self) -> tuple:
        return self.step.path, self.phase


@dataclass
class Runs:
    cases: dict[str, list[TraceRow]] = field(default_factory=lambda: defaultdict(list))
    steps: dict[str, list[Step]] = field(default_factory=lambda: defaultdict(list))
    repeat: int = 0

    @classmethod
    def from_trace(cls, rows: Iterable[TraceRow]):
        runs = cls()
        for row in rows:
            if row['record'] == 'case' and row['kind'] == 'test' and row['reported']:
                runs.cases[row['case_key']].append(row)
                runs.repeat = max(runs.repeat, row['repeat_index'] or 0)
            elif row['record'] == 'step' and row['kind'] == 'test':
                runs.steps[row['execution_id']].append(Step(tuple(Location(**part) for part in row['path']), row))
        return runs

    def boundaries(self, run: TraceRow) -> Iterator[Boundary]:
        stack: list[Step] = []
        for step in sorted(self.steps.get(run['execution_id'], ()), key=lambda step: step.row['position']):
            while stack and step.path[:len(stack[-1].path)] != stack[-1].path:
                yield Boundary(stack.pop(), 'after')
            yield Boundary(step, 'before')
            stack.append(step)
        while stack:
            yield Boundary(stack.pop(), 'after')


def _separated(passed: list, failed: list) -> bool:
    return set(passed).isdisjoint(failed)


def _fingerprints(boundaries: list[Boundary]) -> list[str] | None:
    values = [boundary.step.observation(boundary.phase) for boundary in boundaries]
    if any(value is None or not value.get('fingerprint') for value in values):
        return None
    if len({value['source_kind'] for value in values}) != 1:
        return None
    return [value['fingerprint'] for value in values]


def _signal(boundaries: list[Boundary], pass_count: int) -> str | None:
    if boundaries[0].phase != 'after':
        return None
    outcomes = [boundary.step.outcome() for boundary in boundaries]
    if _separated(outcomes[:pass_count], outcomes[pass_count:]):
        return 'outcome'
    prints = _fingerprints(boundaries)
    if prints and min(Counter(prints).values()) > 1 and _separated(prints[:pass_count], prints[pass_count:]):
        return 'screen'
    return None


def _location(boundary: Boundary) -> dict:
    return {'path': [part._asdict() for part in boundary.step.path], 'phase': boundary.phase}


def _flow_split(values: tuple[Boundary, ...], pass_count: int) -> dict | None:
    locations = [boundary.identity() for boundary in values]
    if not _separated(locations[:pass_count], locations[pass_count:]):
        return None
    passing = _unique_locations(values[:pass_count])
    failing = _unique_locations(values[pass_count:])
    return {'kind': 'control_flow', 'passing_paths': passing, 'failing_paths': failing}


def _unique_locations(boundaries: tuple[Boundary, ...]) -> list[dict]:
    seen = {boundary.identity(): boundary for boundary in boundaries}
    return [_location(boundary) for boundary in seen.values()]


def _rejoin(stream: list[Boundary], indexes: list[dict], positions: list[int]) -> list[int] | None:
    for boundary in stream[positions[0]:]:
        target = boundary.identity()
        matched = [index.get(target, -1) for index in indexes]
        if all(candidate >= position for candidate, position in zip(matched, positions, strict=True)):
            return matched
    return None


def _first_split(runs: Runs, passed: list[TraceRow], failed: list[TraceRow]) -> dict | None:
    streams = [list(runs.boundaries(run)) for run in [*passed, *failed]]
    indexes = [{boundary.identity(): position for position, boundary in enumerate(stream)} for stream in streams]
    positions = [0] * len(streams)
    while all(position < len(stream) for stream, position in zip(streams, positions, strict=True)):
        values = tuple(stream[position] for stream, position in zip(streams, positions, strict=True))
        if all(boundary.identity() == values[0].identity() for boundary in values):
            signal = _signal(list(values), len(passed))
            if signal:
                return {'kind': signal, **_location(values[0])}
            positions = [position + 1 for position in positions]
            continue
        branch = _flow_split(values, len(passed))
        if branch:
            return branch
        joined = _rejoin(streams[0], indexes, positions)
        if joined is None:
            break
        positions = joined
    return None


def _mixed(runs: Runs) -> Iterator[dict]:
    for attempts in runs.cases.values():
        passed = [run for run in attempts if run['status'] == 'PASS']
        failed = [run for run in attempts if run['status'] == 'FAIL' and run.get('code') not in _INFRASTRUCTURE_FAILURES]
        if passed and failed:
            yield {'case': attempts[0]['case'], 'passed': len(passed), 'failed': len(failed),
                   'unscored': len(attempts) - len(passed) - len(failed),
                   'passing_runs': sorted(run['repeat_index'] for run in passed),
                   'failing_runs': sorted(run['repeat_index'] for run in failed),
                   'split': _first_split(runs, passed, failed)}


def write_flaky_runs(trace: Path, target: Path) -> list[dict]:
    with trace.open(encoding='utf-8') as stream:
        runs = Runs.from_trace(json.loads(line) for line in stream)
    flaky = list(_mixed(runs))
    target.write_text(json.dumps({'schema_version': 1, 'repeat': runs.repeat, 'flaky': flaky}, indent=2) + '\n', encoding='utf-8')
    return flaky
