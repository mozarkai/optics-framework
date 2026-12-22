"""Record observations only while the repeat runner is active."""

import hashlib
import hmac
import json
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from secrets import token_bytes
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4
from xml.etree.ElementTree import Element  # nosec B405 - reads the report the runner already built

from lxml import etree, html

from optics_framework.common import keyword_outcome, locator_health
from optics_framework.common.driver_interface import StepObservation
from optics_framework.common.error import Code, explain
from optics_framework.common.events import EntityType, Event, EventStatus
from optics_framework.common.logging_config import internal_logger, mask_secrets
from optics_framework.common.runner.flaky_runs import write_flaky_runs
from optics_framework.common.session_manager import Session


@dataclass(frozen=True)
class TraceTarget:
    path: Path
    invocation: str
    key: bytes


class RepeatTrace:
    """Use invocation-local parts so pool workers never write to the same file."""

    def __init__(self, output: Path):
        self.output = output
        output.mkdir(parents=True, exist_ok=True)
        self.parts = TemporaryDirectory(prefix='.optics-runs-', dir=output)
        self.invocation = uuid4().hex
        self._key = token_bytes(32)
        self._targets: list[TraceTarget] = []

    def target(self) -> TraceTarget:
        target = TraceTarget(Path(self.parts.name) / f'{len(self._targets)}.jsonl', self.invocation, self._key)
        self._targets.append(target)
        return target

    def publish(self, suites: Element) -> list[dict]:
        destination = Path(self.parts.name) / 'runs.jsonl'
        reported = {case.get('id') for case in suites.iter('testcase') if case.get('id')}
        with destination.open('w', encoding='utf-8') as stream:
            aliases = self._write_part_rows(stream, reported)
            self._write_reported_cases(stream, suites, aliases)
        analysis = destination.with_name('flaky.json')
        flaky = write_flaky_runs(destination, analysis)
        destination.replace(self.output / destination.name)
        analysis.replace(self.output / analysis.name)
        return flaky

    def _write_part_rows(self, stream, reported: set[str]) -> dict[str, dict]:
        aliases = {}
        for target in self._targets:
            for row in _read_part(target.path):
                if row['record'] == 'step':
                    stream.write(_jsonl(row))
                elif row['execution_id'] in reported:
                    aliases[row['execution_id']] = row
                elif row['status'] != 'NOT_RUN':
                    stream.write(_jsonl({**row, 'reported': False}))
        return aliases

    def _write_reported_cases(self, stream, suites: Element, aliases: dict[str, dict]) -> None:
        for suite in suites.iter('testsuite'):
            for case in suite.iterfind('testcase'):
                row = aliases.get(case.get('id')) or _reported_case(suite, case, self.invocation, self._key)
                if row is not None:
                    stream.write(_jsonl({**row, 'reported': True}))

    def close(self) -> None:
        self.parts.cleanup()


def _read_part(path: Path) -> Iterator[dict]:
    if not path.is_file():
        return
    with path.open(encoding='utf-8') as stream:
        for line in stream:
            # A worker can be killed during its final write.
            if line.endswith('\n'):
                yield json.loads(line)


def _reported_case(suite: Element, case: Element, invocation: str, key: bytes) -> dict | None:
    kind = case.get('kind')
    if kind is None:
        return None
    problem = case.find('error')
    if problem is None:
        problem = case.find('failure')
    name = case.get('logical_case') or case.get('name', '')
    return {
        'record': 'case', 'schema_version': 1, 'invocation': invocation,
        'case': mask_secrets(name), 'case_key': _digest(name, key),
        'kind': kind, 'repeat_index': int(case.get('repeat_index') or 0) or None,
        'execution_id': case.get('id'), 'assigned_device': mask_secrets(suite.get('device', '')) or None,
        'code': problem.get('code') if problem is not None else None,
        'status': case.get('status'), 'elapsed': float(case.get('time', '0')),
    }


def _jsonl(row: dict) -> str:
    return json.dumps(row, ensure_ascii=True, separators=(',', ':')) + '\n'


def _digest(text: str, key: bytes) -> str:
    return hmac.new(key, text.encode(), hashlib.sha256).hexdigest()


_IGNORED_HTML = frozenset({'script', 'style', 'noscript'})
_IGNORED_NATIVE_ATTRS = frozenset({'bounds', 'index', 'height', 'width', 'x', 'y', 'drawing-order'})


def _is_private_node(node) -> bool:
    return node.get('type', '').lower() in {'password', 'file'} or node.get('password', '').lower() == 'true'


def _keep_attr(key: str, *, web: bool, private: bool) -> bool:
    return (web or key not in _IGNORED_NATIVE_ATTRS) and (not private or key not in {'value', 'text', 'label'})


def _child_content(node, initial_text: str, *, web: bool) -> tuple:
    text = initial_text
    content = []
    for child in node:
        if not isinstance(child.tag, str) or (web and child.tag in _IGNORED_HTML):
            text += child.tail or ''
        else:
            content.extend((_normal_text(text), _source_tree(child, web=web)))
            text = child.tail or ''
    return (*content, _normal_text(text))


def _source_tree(node, *, web: bool) -> tuple:
    private = _is_private_node(node)
    attrs = tuple(sorted((key, mask_secrets(value)) for key, value in node.attrib.items()
                         if _keep_attr(key, web=web, private=private)))
    text = '' if private else node.text or ''
    return node.tag, attrs, _child_content(node, text, web=web)


def _normal_text(text: str | None) -> str:
    return ' '.join(mask_secrets(text or '').split())


def _screen_digest(observation: StepObservation, key: bytes) -> str | None:
    if not observation.source:
        return None
    web = observation.source_kind.endswith('_html')
    if web:
        tree = html.fromstring(observation.source, parser=html.HTMLParser(no_network=True))
    else:
        tree = etree.fromstring(observation.source.encode(), parser=etree.XMLParser(resolve_entities=False, no_network=True))
    normalized = _jsonl({'tree': _source_tree(tree, web=web)})
    return _digest(normalized, key)


@dataclass
class RunningStep:
    path: tuple[tuple[str, int, str, int], ...]
    position: int
    start: float
    before: dict | None
    overhead: float
    children: Counter = field(default_factory=Counter)


class RepeatRecorder:
    """Receive the runner's events in the keyword's own context, where source and secrets are available."""

    def __init__(self, target: TraceTarget, session: Session):
        self.target = target
        self.session = session
        self._case: dict[str, Any] | None = None
        self._module = ''
        self._modules: Counter = Counter()
        self._index = 0
        self._position = 0
        self._overhead = 0.0
        self._step: RunningStep | None = None
        self._device: str | None = None
        self._previous: str | None = None
        for current in (session, *session.devices.values()):
            if current.driver is not None:
                for driver in current.driver.instances:
                    driver.enable_repeat_observation()

    def event(self, event: Event) -> None:
        if event.entity_type == EntityType.TEST_CASE:
            self._case_event(event)
        elif self._case is not None and event.entity_type == EntityType.MODULE and event.status is EventStatus.RUNNING:
            self._module = event.name
            self._modules[event.name] += 1
            self._index = 0
            self._device = event.extra.get('device')
        elif self._case is not None and event.entity_type == EntityType.KEYWORD:
            self._keyword_event(event)

    def _case_event(self, event: Event) -> None:
        kind = event.extra.get('kind')
        if kind is None:
            return
        label = event.extra.get('logical_case', event.name)
        if event.status is EventStatus.RUNNING:
            self._case = {'execution_id': event.entity_id, 'case': label, 'kind': kind,
                          'case_key': _digest(label, self.target.key),
                          'repeat_index': int(event.extra.get('repeat_index', '0')) or None,
                          'assigned_device': next(iter(self.session.devices)) if len(self.session.devices) == 1 else None,
                          'previous_case': self._previous, 'started_at': event.start_time or event.timestamp}
            self._modules.clear()
            self._position = 0
        elif self._case is not None and self._case['execution_id'] == event.entity_id:
            self._write('case', status=event.status.value, code=event.code, elapsed=event.elapsed)
            if kind == 'test':
                self._previous = label
            self._case = self._step = None

    def _keyword_event(self, event: Event) -> None:
        if event.status is EventStatus.RUNNING:
            self._index += 1
            self._step = self._start(((self._module, self._modules[self._module], event.name, self._index),))
        elif self._step is not None:
            step, self._step = self._step, None
            self._finish(step, event.status.value, event.code, event.elapsed, rescued=locator_health.rescues(event.extra))

    def finish_interrupted(self) -> None:
        if self._step is not None:
            self._finish(self._step, 'ERROR', Code.E0706.value, None, read_after=False)
        if self._case is not None:
            self._write('case', status='ERROR', code=Code.E0706.value, elapsed=None)

    def child(self, module: str, index: int, keyword: str):
        return nullcontext() if self._step is None else self._child_step(self._step, module, index, keyword)

    @contextmanager
    def _child_step(self, parent: RunningStep, module: str, index: int, keyword: str) -> Iterator[None]:
        parent.children[(module, index, keyword)] += 1
        step = self._start((*parent.path, (module, parent.children[(module, index, keyword)], keyword, index)))
        self._step = step
        outcome = keyword_outcome.current()
        start = len(outcome.locators) if outcome else 0
        try:
            yield
        except (KeyboardInterrupt, SystemExit):
            # Record the child the stop landed in before the parent takes its place; the stopped screen is not read.
            self._finish(step, 'ERROR', Code.E0706.value, None, read_after=False)
            raise
        except Exception as failure:
            self._finish(step, 'FAIL', explain(failure).code, None)
            raise
        else:
            rescued = locator_health.rescued(outcome.locators[start:]) if outcome else None
            self._finish(step, 'PASS', None, None, rescued=rescued)
        finally:
            self._step = parent

    def _start(self, path: tuple) -> RunningStep:
        start = time.monotonic()
        overhead = self._overhead
        self._position += 1
        return RunningStep(path, self._position, start, self._observe(), overhead)

    def _finish(
        self, step: RunningStep, status: str, code: str | None, elapsed: float | None, *,
        read_after: bool = True, rescued: list[dict] | None = None,
    ) -> None:
        if elapsed is None:
            elapsed = time.monotonic() - step.start
        elapsed = max(0.0, elapsed - (self._overhead - step.overhead))
        path = [{'module': mask_secrets(module), 'occurrence': occurrence, 'keyword': mask_secrets(keyword), 'index': index}
                for module, occurrence, keyword, index in step.path]
        row = {'path': path, 'position': step.position, 'elapsed': elapsed, 'status': status, 'code': code,
               'device': mask_secrets(self._device or '') or None, 'before': step.before}
        # A loop or condition's event summarizes its children. Only the child owns the rescue in the trace.
        if rescued and not step.children:
            row["fallback"] = rescued
        try:
            after = self._observe() if read_after else None
        except (KeyboardInterrupt, SystemExit):
            # A stop during the read after a finished keyword still leaves that keyword's row, without the read.
            self._write('step', **row, after=None)
            raise
        self._write('step', **row, after=after)

    def _observe(self) -> dict | None:
        start = time.monotonic()
        try:
            return self._read_screen()
        finally:
            self._overhead += time.monotonic() - start

    def _read_screen(self) -> dict | None:
        session = self.session.devices.get(self._device, self.session)
        driver = session.driver.active_instance if session.driver is not None else None
        if driver is None:
            return None
        try:
            observed = session.on_device(driver.observe_repeat_step)
        except Exception as failure:
            internal_logger.debug('Repeat observation unavailable (%s)', type(failure).__name__)
            return None
        if observed is None:
            return None
        try:
            digest = _screen_digest(observed, self.target.key)
        except (etree.LxmlError, ValueError, RecursionError):
            digest = None
        return {'source_kind': observed.source_kind, 'fingerprint': digest, 'pending_requests': observed.pending_requests}

    def _write(self, record: str, **fields: Any) -> None:
        start = time.monotonic()
        row = {key: mask_secrets(value) if isinstance(value, str) else value for key, value in self._case.items()}
        with self.target.path.open('a', encoding='utf-8') as stream:
            stream.write(_jsonl({'record': record, 'schema_version': 1, 'invocation': self.target.invocation, **row, **fields}))
        self._overhead += time.monotonic() - start
