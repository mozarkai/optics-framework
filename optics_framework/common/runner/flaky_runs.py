"""Find the first comparable difference between passed and failed repeat attempts."""

import json
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, NamedTuple

from optics_framework.common.error import Code
from optics_framework.common.locator_health import rescue_lines
from optics_framework.common.runner.event_stream import OutputMode, resolve_output_mode
from optics_framework.common.runner.flaky_causes import compare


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
    shared: Boundary | None = None
    while all(position < len(stream) for stream, position in zip(streams, positions, strict=True)):
        values = tuple(stream[position] for stream, position in zip(streams, positions, strict=True))
        if all(boundary.identity() == values[0].identity() for boundary in values):
            signal = _signal(list(values), len(passed))
            if signal:
                return {'kind': signal, **_location(values[0])}
            shared = values[0]
            positions = [position + 1 for position in positions]
            continue
        branch = _flow_split(values, len(passed))
        if branch:
            # The last boundary every attempt shared is where the causes of the branch are looked for.
            return {**branch, **(_location(shared) if shared is not None else {})}
        joined = _rejoin(streams[0], indexes, positions)
        if joined is None:
            break
        positions = joined
    return None


def _matched_steps(runs: Runs, attempts: list[TraceRow]) -> dict[tuple[Location, ...], list[TraceRow]]:
    maps = [{step.path: step.row for step in runs.steps.get(run['execution_id'], ())} for run in attempts]
    return {path: [step_map[path] for step_map in maps] for path in maps[0]
            if all(path in step_map for step_map in maps[1:])}


def _previous_step(runs: Runs, run: TraceRow, path: tuple[Location, ...], phase: str, matched: dict):
    previous = None
    for boundary in runs.boundaries(run):
        if boundary.identity() == (path, phase):
            return previous
        if boundary.phase == 'after' and boundary.step.path in matched:
            previous = boundary.step.path
    return None


def _compare_runs(runs: Runs, passed: list[TraceRow], failed: list[TraceRow], split: dict | None) -> dict:
    attempts = [*passed, *failed]
    matched = _matched_steps(runs, attempts)
    path = tuple(Location(**part) for part in (split or {}).get('path', []))
    previous = _previous_step(runs, passed[0], path, split['phase'], matched) if path else None
    assigned = [run.get('assigned_device') for run in attempts]
    # A split before a step that holds the branch (a Condition) cannot blame that step's time: it includes the branch.
    encloses = bool(path) and split['phase'] == 'before'
    causes, comparisons, count = compare(assigned, len(passed), matched, path, previous, encloses=encloses)
    return {'causes': causes, 'comparisons_at_split': comparisons, 'comparison_count': count}


def _rescued_runs(runs: Runs, attempts: list[TraceRow]) -> list[dict]:
    """Group observations by step and locator pair, without claiming a miss caused a failure."""
    groups = {}
    for attempt in attempts:
        result = 'passing_runs' if attempt['status'] == 'PASS' else 'failing_runs'
        misses = ((step, use, miss) for step in runs.steps.get(attempt['execution_id'], ())
                  for use in step.row.get('fallback', ()) for miss in use['missed'])
        for step, use, miss in misses:
            key = (step.path, use['element'], miss['locator'], use['locator'])
            group = groups.setdefault(key, {
                'path': step.row['path'], 'element': use['element'], 'missed': miss['locator'],
                'passed': use['locator'], 'passing_runs': [], 'failing_runs': [],
            })
            indices = group[result]
            if not indices or indices[-1] != attempt['repeat_index']:
                indices.append(attempt['repeat_index'])
    return list(groups.values())


def _mixed(runs: Runs) -> Iterator[dict]:
    for attempts in runs.cases.values():
        passed = [run for run in attempts if run['status'] == 'PASS']
        failed = [run for run in attempts if run['status'] == 'FAIL' and run.get('code') not in _INFRASTRUCTURE_FAILURES]
        if passed and failed:
            split = _first_split(runs, passed, failed)
            rescues = _rescued_runs(runs, sorted([*passed, *failed], key=lambda run: run['repeat_index']))
            yield {**({'fallback': rescues} if rescues else {}), 'case': attempts[0]['case'], 'passed': len(passed), 'failed': len(failed),
                   'unscored': len(attempts) - len(passed) - len(failed),
                   'passing_runs': sorted(run['repeat_index'] for run in passed),
                   'failing_runs': sorted(run['repeat_index'] for run in failed),
                   'split': split, **_compare_runs(runs, passed, failed, split)}


def write_flaky_runs(trace: Path, target: Path) -> list[dict]:
    with trace.open(encoding='utf-8') as stream:
        runs = Runs.from_trace(json.loads(line) for line in stream)
    flaky = list(_mixed(runs))
    target.write_text(json.dumps({'schema_version': 1, 'repeat': runs.repeat, 'flaky': flaky}, indent=2) + '\n', encoding='utf-8')
    return flaky


def _write_line(line: str, stream: Any = None) -> None:
    out = sys.stdout if stream is None else stream
    try:
        out.write(f'{line}\n')
    except UnicodeEncodeError:
        encoding = getattr(out, 'encoding', None) or 'ascii'
        out.write(line.encode(encoding, 'replace').decode(encoding) + '\n')
    out.flush()


def emit_flaky_cases(flaky: list[dict], output: OutputMode) -> None:
    mode = resolve_output_mode(output)
    if mode is OutputMode.NONE:
        return
    for case in flaky:
        if mode is OutputMode.JSONL:
            _write_line(json.dumps({'entity_type': 'flaky_case', 'name': case['case'], 'details': case}))
            continue
        split = case['split']
        if split is None:
            location = 'split unresolved'
        elif split['kind'] == 'control_flow':
            anchor = split.get('path')
            location = (f"control flow differs at step {anchor[-1]['index']} {anchor[-1]['module']} › {anchor[-1]['keyword']}"
                        if anchor else 'control flow differs')
        else:
            step = split['path'][-1]
            location = f"step {step['index']} {step['module']} › {step['keyword']}"
        names = ', '.join(item['kind'].replace('_', ' ') for item in case['causes'])
        cause = f"likely {names} ({case['causes'][0]['summary']})" if names else 'cause unresolved'
        _write_line(f"Flaky {case['case']} · {case['failed']}/{case['passed'] + case['failed']} failed · {location} · {cause}")
        for line in rescue_lines(case):
            _write_line(f"  {line}")
