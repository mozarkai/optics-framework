"""Repeat a real project with the same Chrome channel used for the CLI proof."""

import csv
import io
import json
import os
import signal
import subprocess
import sys
from collections import Counter
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from math import comb
from pathlib import Path
from threading import Event, Thread
from xml.etree import ElementTree

import pytest

from optics_framework.helper.device_pool import run_pool
from optics_framework.helper.execute import run_project

pytestmark = pytest.mark.black_box

FIXTURE = Path(__file__).parent / 'web_fixture' / 'state.html'

STACK = '''\
driver_sources:
  - playwright:
      enabled: true
      capabilities:
        channel: chrome
        headless: true
        viewport: {width: %d, height: 800}
elements_sources:
  - playwright_find_element:
      enabled: true
'''


def _write_csv(path, headers, rows):
    with path.open('w', newline='', encoding='utf-8') as out:
        writer = csv.writer(out)
        writer.writerow(headers)
        writer.writerows(rows)


def _project(path, mode, cases, modules):
    config = 'save_captures: false\nhalt_duration: 0\n'
    if mode == 'pool':
        config += 'devices:\n'
        for name, width in [('Wide', 1024), ('Narrow', 480)]:
            config += f'  {name}:\n' + ''.join(f'    {line}\n' for line in (STACK % width).splitlines())
    else:
        config += STACK % 1024
    (path / 'config.yaml').write_text(config)
    _write_csv(path / 'cases.csv', ('test_case', 'test_step'), cases)
    _write_csv(path / 'modules.csv', ('module_name', 'module_step', 'param_1', 'param_2', 'param_3'), modules)
    return path / 'execution_output'


def _launch(path, mode, repeat, **kwargs):
    if mode == 'pool':
        return run_pool(str(path), ['Wide', 'Narrow'], repeat=repeat, use_printer=False, **kwargs)
    return run_project(str(path), runner='pytest' if mode == 'pytest' else 'test_runner', repeat=repeat,
                       use_printer=False, **kwargs)


def _rows(output):
    return [json.loads(line) for line in (output / 'runs.jsonl').read_text().splitlines()]


@pytest.fixture(scope='module', autouse=True)
def _chrome_available():
    sync = pytest.importorskip('playwright.sync_api')
    with sync.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(channel='chrome', headless=True)
        except sync.Error as error:
            if os.environ.get('CI'):
                raise
            pytest.skip(f'Chrome channel unavailable: {error}')
        browser.close()


@pytest.mark.parametrize('mode', ['single', 'pool', 'pytest'])
@pytest.mark.parametrize('repeat', [1, 3])
def test_repeat_runs_the_selected_fixture_wrapped_case(tmp_path, mode, repeat):
    out = _project(tmp_path, mode, [
        ('Suite Setup', 'Open'), ('Test Setup', 'Setup'), ('Probe', 'Probe'),
        ('Ignored', 'Ignored'), ('Test Teardown', 'Teardown'), ('Suite Teardown', 'Close'),
    ], [
        ('Open', 'Launch App', FIXTURE.as_uri()),
        ('Setup', 'Assert Presence', 'css=#city', '0'),
        ('Probe', 'Run Loop', 'Child', '2'),
        ('Child', 'Assert Presence', 'css=#city', '0'),
        ('Ignored', 'Assert Presence', 'css=#missing', '0'),
        ('Teardown', 'Assert Presence', 'css=#city', '0'),
        ('Close', 'Close And Terminate App'),
    ])

    assert _launch(tmp_path, mode, repeat, include=['Probe']) is True
    junit = ElementTree.parse(out / 'junit_output.xml')
    regular = [node for node in junit.iter('testcase') if node.get('kind') == 'test']
    expected = 2 if mode == 'pool' and repeat == 1 else repeat
    assert len(regular) == expected
    assert {node.get('status') for node in regular} == {'PASS'}
    if repeat == 1:
        assert {node.get('name') for node in regular} == {'Probe'}
        assert not (out / 'runs.jsonl').exists()
        assert not (out / 'flaky.json').exists()
        return
    rows = _rows(out)
    cases = [row for row in rows if row['record'] == 'case']
    assert Counter(row['kind'] for row in cases if row['repeat_index']) == {'test': 3, 'setup': 3, 'teardown': 3}
    assert {node.get('repeat_index') for node in regular} == {'1', '2', '3'}
    assert {node.get('logical_case') for node in regular} == {'Probe'}
    assert len({node.get('id') for node in regular}) == 3
    assert {row['execution_id'] for row in cases if row['kind'] == 'test' and row['reported']} == {node.get('id') for node in regular}
    children = [row for row in rows if row['record'] == 'step' and len(row['path']) == 2]
    assert [(index, sorted(row['path'][-1]['occurrence'] for row in children if row['repeat_index'] == index))
            for index in range(1, repeat + 1)] == [(1, [1, 2]), (2, [1, 2]), (3, [1, 2])]
    assert {row['path'][-1]['keyword'] for row in children} == {'Assert Presence'}
    assert all(row['before']['fingerprint'] == row['after']['fingerprint'] for row in children)
    if mode != 'pool':
        assert Counter(row['kind'] for row in cases if row['repeat_index'] is None) == {'suite_setup': 1, 'suite_teardown': 1}
    else:
        report = (out / 'report.html').read_text()
        assert 'test cases repeated 3 times across the pool' in report
        case_rows = [report.index(f'>Probe [run {index}]</th>') for index in range(1, 4)]
        assert case_rows == sorted(case_rows)


class _QuoteSite(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - HTTP server dispatch
        if self.path.startswith('/quote?'):
            self.send_response(200)
            self.send_header('Content-Length', '2')
            self.end_headers()
            self.wfile.flush()
            self.server.requested_quote.set()
            if self.path == '/quote?fast=1' or self.server.release_quote.wait(10):
                try:
                    self.wfile.write(b'ok')
                except (BrokenPipeError, ConnectionResetError):
                    pass
            return
        page = FIXTURE.with_name('repeat_quote.html') if self.path.split('?')[0] == '/repeat_quote.html' else FIXTURE
        body = page.read_bytes()
        self.send_response(200)
        self.send_header('Content-Type', 'text/html')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


@contextmanager
def _quote_server():
    for port in range(8141, 8150):
        try:
            server = ThreadingHTTPServer(('127.0.0.1', port), _QuoteSite)
        except OSError:
            continue
        break
    else:
        pytest.fail('No free port for the local Chrome fixture')
    server.release_quote = Event()
    server.requested_quote = Event()
    thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{port}', server.requested_quote
    finally:
        server.release_quote.set()
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize('mode', ['single', 'pool', 'pytest'])
def test_repeat_preserves_failures_and_records_browser_state_without_secrets(tmp_path, mode):
    with _quote_server() as (site, _):
        secret = 'fixture-value-should-be-masked'
        module = f'UI {secret}'
        out = _project(tmp_path, mode, [(f'Probe {secret}', module)], [
            (module, 'Launch App', site),
            (module, 'Execute Script', f"return fetch('/quote?token={secret}').then(response => {{ window.quote = response.text() }})"),
            (module, 'Enter Text', 'css=#city', f'@:{secret}'),
            (module, 'Execute Script', "return document.querySelector('#terms').click()"),
            (module, 'Assert Presence', 'css=#missing', '0'),
        ])
        assert _launch(tmp_path, mode, 4) is False

    rows = _rows(out)
    assert secret not in (out / 'runs.jsonl').read_text()
    cases = [row for row in rows if row['record'] == 'case' and row['reported']]
    assert sorted((row['repeat_index'], row['status'], row['code']) for row in cases) == [(i, 'FAIL', 'E0201') for i in range(1, 5)]
    by_step = {index: [row for row in rows if row['record'] == 'step' and row['position'] == index] for index in range(1, 6)}
    assert all(Counter(row['repeat_index'] for row in group) == {1: 1, 2: 1, 3: 1, 4: 1} for group in by_step.values())
    assert all(row['after']['pending_requests'].get('fetch') == 1 for row in by_step[2])
    assert all(row['before']['pending_requests'].get('fetch') == 1 for row in by_step[3])
    assert all(row['before']['fingerprint'] != row['after']['fingerprint'] for row in by_step[4])
    assert all(row['before']['fingerprint'] == row['after']['fingerprint'] for row in by_step[5])
    assert all(row['status'] == 'FAIL' and row['code'] == 'E0201' for row in by_step[5])
    assert not list(out.glob('.optics-runs-*'))


HELD = "return fetch('/quote?held=1').then(response => response.text())"
# A tile whose copy, as the read after a keyword makes one, asks the server for a quote and then stays busy.
SLOW_COPY = (
    "customElements.define('slow-tile', class extends HTMLElement { constructor() { super(); if (window.tileMade) {"
    " const request = new XMLHttpRequest(); request.open('GET', '/quote?fast=1', false); request.send();"
    " const start = performance.now(); while (performance.now() - start < 3000) {} } window.tileMade = true; } });"
    " document.body.append(document.createElement('slow-tile')); return 1"
)


@pytest.mark.skipif(sys.platform == 'win32', reason='Send a POSIX signal to the executing subprocess')
@pytest.mark.parametrize(('steps', 'stopped'), [
    ([('UI', 'Execute Script', HELD)], [('Execute Script', 1, 'ERROR', 'E0706')]),
    ([('UI', 'Run Loop', 'Hold', '1'), ('Hold', 'Execute Script', HELD)],
     [('Execute Script', 2, 'ERROR', 'E0706'), ('Run Loop', 1, 'ERROR', 'E0706')]),
    ([('UI', 'Run Loop', 'Tile', '1'), ('Tile', 'Execute Script', SLOW_COPY)],
     [('Execute Script', 2, 'PASS', None), ('Run Loop', 1, 'ERROR', 'E0706')]),
], ids=['keyword', 'nested keyword', 'read after a nested keyword'])
def test_stopping_a_repeat_reports_the_interrupted_step_and_pending_attempts(tmp_path, steps, stopped):
    with _quote_server() as (site, requested):
        out = _project(tmp_path, 'single', [('Probe', 'UI')], [
            ('UI', 'Launch App', site),
            *steps,
            ('UI', 'Assert Presence', 'css=#city', '0'),
        ])
        cmd = [sys.executable, '-m', 'optics_framework.helper.cli', 'execute', str(tmp_path), '--repeat', '3', '--output', 'none']
        with subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as run:
            try:
                assert requested.wait(20), 'Chrome did not reach the held request'
                run.send_signal(signal.SIGTERM)
                assert run.wait(20) == 143
            finally:
                if run.poll() is None:
                    run.kill()

    rows = _rows(out)
    steps = [row for row in rows if row['record'] == 'step']
    assert [(row['path'][-1]['keyword'], len(row['path']), row['status'], row['code']) for row in steps] == [
        ('Launch App', 1, 'PASS', None), *stopped,
    ]
    assert all(row['after'] is None for row in steps[1:])
    assert sorted((row['repeat_index'], row['status'], row['reported']) for row in rows if row['record'] == 'case') == [
        (1, 'ERROR', True), (2, 'NOT_RUN', True), (3, 'NOT_RUN', True),
    ]


@pytest.mark.parametrize(('mode', 'repeat', 'kind', 'keyword', 'step'), [
    ('single', 2, 'outcome', 'Assert Presence', 3),
    ('single', 8, 'screen', 'Press Element', 2),
    ('pool', 8, 'screen', 'Press Element', 2),
])
def test_repeat_reports_the_first_difference_and_omits_uniform_results(tmp_path, mode, repeat, kind, keyword, step):
    quote = FIXTURE.with_name('repeat_quote.html').as_uri()
    out = _project(tmp_path, mode, [('Quote', 'Review'), ('Stable', 'Profile'), ('Broken', 'Permanent failure')], [
        ('Review', 'Launch App', quote),
        ('Review', 'Press Element', 'css=#review'),
        ('Review', 'Assert Presence', 'css=#ready', '0'),
        ('Profile', 'Launch App', FIXTURE.as_uri()),
        ('Profile', 'Assert Presence', 'css=#city', '0'),
        ('Permanent failure', 'Launch App', FIXTURE.as_uri()),
        ('Permanent failure', 'Assert Presence', 'css=#absent', '0'),
    ])
    assert _launch(tmp_path, mode, repeat) is False

    analysis = json.loads((out / 'flaky.json').read_text())
    assert analysis['repeat'] == repeat
    assert [item['case'] for item in analysis['flaky']] == ['Quote']
    case = analysis['flaky'][0]
    assert case['passed'] + case['failed'] == repeat
    assert case['unscored'] == 0
    assert case['split'] == {'kind': kind, 'phase': 'after',
                             'path': [{'module': 'Review', 'occurrence': 1, 'keyword': keyword, 'index': step}]}


def test_repeat_locates_the_first_different_branch_in_a_nested_module(tmp_path):
    quote = FIXTURE.with_name('repeat_quote.html').as_uri()
    out = _project(tmp_path, 'single', [('Quote', 'Review')], [
        ('Review', 'Launch App', quote),
        ('Review', 'Execute Script', "return window.quoteAvailable() ? 'available' : 'unavailable'", 'store_as=readiness'),
        ('Review', 'Condition', '${readiness} == "available"', 'Confirm', 'Missing'),
        ('Confirm', 'Assert Presence', 'css=#review', '0'),
        ('Missing', 'Assert Presence', 'css=#missing', '0'),
    ])
    assert _launch(tmp_path, 'single', 4) is False

    analysis = json.loads((out / 'flaky.json').read_text())
    case, = analysis['flaky']
    assert case['passing_runs'] == [1, 3]
    assert case['failing_runs'] == [2, 4]
    split = case['split']
    assert split['kind'] == 'control_flow'
    assert split['passing_paths'] == [{'phase': 'before', 'path': [
        {'module': 'Review', 'occurrence': 1, 'keyword': 'Condition', 'index': 3},
        {'module': 'Confirm', 'occurrence': 1, 'keyword': 'Assert Presence', 'index': 1},
    ]}]
    assert split['failing_paths'] == [{'phase': 'before', 'path': [
        {'module': 'Review', 'occurrence': 1, 'keyword': 'Condition', 'index': 3},
        {'module': 'Missing', 'occurrence': 1, 'keyword': 'Assert Presence', 'index': 1},
    ]}]


def test_repeat_rejoins_after_branches_that_both_outcome_groups_take(tmp_path):
    quote = FIXTURE.with_name('repeat_quote.html').as_uri()
    out = _project(tmp_path, 'single', [('Quote', 'Review')], [
        ('Review', 'Launch App', quote),
        ('Review', 'Execute Script', "return window.estimateShown() ? 'estimate' : 'receipt'", 'store_as=panel'),
        ('Review', 'Condition', '${panel} == "estimate"', 'Estimate', 'Receipt'),
        ('Review', 'Press Element', 'css=#review'),
        ('Review', 'Assert Presence', 'css=#ready', '0'),
        ('Estimate', 'Assert Presence', 'css=#review', '0'),
        ('Receipt', 'Assert Presence', 'css=#review', '0'),
    ])
    assert _launch(tmp_path, 'single', 8) is False

    case, = json.loads((out / 'flaky.json').read_text())['flaky']
    assert case['split'] == {'kind': 'screen', 'phase': 'after', 'path': [
        {'module': 'Review', 'occurrence': 1, 'keyword': 'Press Element', 'index': 4},
    ]}


@pytest.mark.parametrize('mode', ['single', 'pool'])
@pytest.mark.parametrize('repeat', [2, 16])
@pytest.mark.parametrize('kind', ['timing', 'device', 'screen_state', 'network'])
def test_repeat_names_causes_with_enough_chrome_runs(tmp_path, capsys, mode, repeat, kind):
    with _quote_server() as (site, _):
        quote = f'{site}/repeat_quote.html'
        cases = [('Quote', 'Review')]
        opening = ('Review', 'Launch App', quote)
        review = ('Review', 'Press Element', 'css=#review')
        check = ('Review', 'Assert Presence', 'css=#ready', '0')
        if kind == 'timing':
            steps = [opening, ('Review', 'Execute Script', 'return window.prepareQuote()'), review, check]
        elif kind == 'device':
            steps = [opening, ('Review', 'Execute Script', 'return window.reviewByViewport()'), check]
        elif kind == 'network':
            steps = [opening, ('Review', 'Execute Script', 'return window.loadQuote()'), review, check]
        else:
            prior = 'Previous case' if mode == 'single' else 'Per-case Setup'
            cases.insert(0, (prior, 'Draft'))
            steps = [('Draft', 'Launch App', quote), ('Draft', 'Execute Script', 'return window.leaveDraft()'),
                     ('Review', 'Assert Presence', 'css=#ready', '1')]
        out = _project(tmp_path, mode, cases, steps)
        passed = _launch(tmp_path, mode, repeat, output='jsonl')

    analysis = json.loads((out / 'flaky.json').read_text())
    assert analysis['repeat'] == repeat
    report = (out / 'report.html').read_text()
    assert '<h2>Flaky</h2>' in report
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith('{')]
    summaries = [event for event in events if event['entity_type'] == 'flaky_case']
    assert [event['details'] for event in summaries] == analysis['flaky']
    if mode == 'single' and kind == 'device':
        assert passed is True
        assert analysis['flaky'] == []
        return
    if repeat == 2:
        assert all(case['causes'] == [] for case in analysis['flaky'])
        return

    assert passed is False
    case, = analysis['flaky']
    assert case['case'] == 'Quote'
    assert case['failed'] > 0
    assert case['passed'] > 0
    assert case['failed'] + case['passed'] == repeat
    cause, = [item for item in case['causes'] if item['kind'] == kind]
    assert 0 < cause['p_value'] <= cause['adjusted_p_value'] <= 0.05
    assert cause['summary'] in report
    if kind == 'device':
        assert cause['device'] == 'Narrow'
        assert cause['passed'] == cause['elsewhere_failed'] == 0
        assert cause['p_value'] == pytest.approx(1 / comb(repeat, case['failed']))
        assert case['failed'] == case['passed'] == repeat // 2
    elif kind == 'timing':
        assert cause['failing_range_s'][0] > cause['passing_range_s'][1]
        assert cause['path'][-1]['index'] == 2
        assert case['split']['path'][-1]['index'] == 3
        timings = [item for item in case['comparisons_at_split'] if item['kind'] == 'timing' and item['adjusted_p_value'] <= 0.05]
        assert {item['path'][-1]['index'] for item in timings} == {2, 3}
    elif kind == 'screen_state':
        assert set(cause['passing_fingerprints']).isdisjoint(cause['failing_fingerprints'])
        assert case['split']['path'][-1]['index'] == 1
        assert all(item['kind'] != 'timing' for item in case['causes'])
    else:
        assert cause['failed_with_open_requests'] == case['failed']
        assert cause['passed_with_open_requests'] == 0


@pytest.mark.parametrize('kind', ['timing', 'network'])
def test_repeat_names_a_cause_when_one_passing_run_overlaps_the_failures(tmp_path, kind):
    with _quote_server() as (site, _):
        work = 'return window.prepareQuote()' if kind == 'timing' else 'return window.loadQuote()'
        out = _project(tmp_path, 'single', [('Quote', 'Review')], [
            ('Review', 'Launch App', f'{site}/repeat_quote.html?noise=1'),
            ('Review', 'Execute Script', work),
            ('Review', 'Press Element', 'css=#review'),
            ('Review', 'Assert Presence', 'css=#ready', '0'),
        ])
        assert _launch(tmp_path, 'single', 20) is False

    case, = json.loads((out / 'flaky.json').read_text())['flaky']
    assert (case['passed'], case['failed']) == (10, 10)
    cause, = [item for item in case['causes'] if item['kind'] == kind]
    assert cause['adjusted_p_value'] <= 0.05
    if kind == 'timing':
        assert cause['path'][-1]['index'] == 2
        assert cause['passing_range_s'][1] > cause['failing_range_s'][0]
    else:
        assert (cause['passed_with_open_requests'], cause['failed_with_open_requests']) == (1, 10)


def test_repeat_corrects_for_multiple_chrome_comparisons(tmp_path):
    quote = FIXTURE.with_name('repeat_quote.html').as_uri()
    out = _project(tmp_path, 'single', [('Quote', 'Review')], [
        ('Review', 'Launch App', quote),
        ('Review', 'Execute Script', 'return window.prepareQuote()'),
        ('Review', 'Press Element', 'css=#review'),
        ('Review', 'Assert Presence', 'css=#ready', '0'),
    ])
    assert _launch(tmp_path, 'single', 8) is False

    case, = json.loads((out / 'flaky.json').read_text())['flaky']
    assert (case['passed'], case['failed']) == (4, 4)
    preceding, = [item for item in case['comparisons_at_split']
                  if item['kind'] == 'timing' and item['path'][-1]['index'] == 2]
    assert preceding['p_value'] == pytest.approx(2 / comb(8, 4))
    assert preceding['p_value'] < 0.05 < preceding['adjusted_p_value']
    assert case['causes'] == []


def test_repeat_cli_writes_one_flaky_jsonl_event_and_escapes_the_report(tmp_path):
    from playwright.sync_api import sync_playwright

    name = 'Quote <b>draft</b>'
    quote = FIXTURE.with_name('repeat_quote.html').as_uri()
    out = _project(tmp_path, 'single', [(name, 'Review')], [
        ('Review', 'Launch App', quote),
        ('Review', 'Press Element', 'css=#review'),
        ('Review', 'Assert Presence', 'css=#ready', '0'),
    ])
    config = tmp_path / 'config.yaml'
    config.write_text(config.read_text().replace('save_captures: false', 'save_captures: true') +
                      '  - playwright_screenshot:\n      enabled: true\n')
    command = [sys.executable, '-m', 'optics_framework.helper.cli', 'execute', str(tmp_path),
               '--repeat', '4', '--output', 'jsonl']
    run = subprocess.run(command, capture_output=True, text=True, timeout=30)
    assert run.returncode == 1
    events = [json.loads(line) for line in run.stdout.splitlines()]
    event, = [row for row in events if row['entity_type'] == 'flaky_case']
    assert event['name'] == name
    assert event['details']['failing_runs'] == [2, 4]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel='chrome', headless=True)
        try:
            page = browser.new_page()
            page.goto((out / 'report.html').as_uri())
            flaky = page.locator('section').filter(has=page.get_by_role('heading', name='Flaky', exact=True))
            assert flaky.get_by_role('heading', name=name, exact=True).count() == 1
            failed = page.get_by_role('row').filter(has=page.get_by_role('rowheader', name=f'{name} [run 2]', exact=True))
            failed.get_by_role('button').click()
            detail = page.locator('#' + failed.get_by_role('button').get_attribute('aria-controls'))
            screenshot = detail.get_by_role('img')
            assert screenshot.evaluate('img => img.decode().then(() => img.naturalWidth)') > 0
        finally:
            browser.close()


def test_repeat_names_the_screen_the_keyword_before_the_split_started_from(tmp_path):
    quote = FIXTURE.with_name('repeat_quote.html').as_uri() + '?draftGate=1'
    out = _project(tmp_path, 'single', [('Previous case', 'Draft'), ('Quote', 'Review')], [
        ('Draft', 'Launch App', quote),
        ('Draft', 'Execute Script', 'return window.leaveDraft()'),
        ('Review', 'Launch App', quote),
        ('Review', 'Press Element', 'css=#review'),
        ('Review', 'Assert Presence', 'css=#ready', '0'),
    ])
    assert _launch(tmp_path, 'single', 16) is False

    case, = json.loads((out / 'flaky.json').read_text())['flaky']
    assert case['split']['path'][-1]['keyword'] == 'Press Element'
    # The page the review opens looks the same every time; the one the previous case left behind does not.
    cause, = [item for item in case['causes'] if item['kind'] == 'screen_state']
    assert cause['path'][-1]['keyword'] == 'Launch App'
    assert set(cause['passing_fingerprints']).isdisjoint(cause['failing_fingerprints'])


def test_repeat_names_a_cause_before_a_branch_the_outcome_groups_take_differently(tmp_path, capsys):
    quote = FIXTURE.with_name('repeat_quote.html').as_uri()
    out = _project(tmp_path, 'single', [('Quote', 'Review')], [
        ('Review', 'Launch App', quote),
        ('Review', 'Execute Script', "window.prepareQuote(); return window.quotePrepared() ? 'available' : 'late'",
         'store_as=readiness'),
        ('Review', 'Condition', '${readiness} == "available"', 'Confirm', 'Missing'),
        ('Confirm', 'Assert Presence', 'css=#review', '0'),
        ('Missing', 'Assert Presence', 'css=#missing', '0'),
    ])
    assert _launch(tmp_path, 'single', 16, output='plain') is False

    case, = json.loads((out / 'flaky.json').read_text())['flaky']
    split = case['split']
    assert (split['kind'], split['phase'], split['path'][-1]['keyword']) == ('control_flow', 'before', 'Condition')
    cause, = [item for item in case['causes'] if item['kind'] == 'timing']
    assert cause['path'][-1]['index'] == 2
    line, = [line for line in capsys.readouterr().out.splitlines() if line.startswith('Flaky ')]
    assert 'control flow differs at step 3 Review › Condition' in line
    assert 'likely timing' in line


def _with_captures(config):
    text = config.read_text().replace('save_captures: false', 'save_captures: true')
    if 'devices:' in text:
        text = text.replace('    elements_sources:\n', '    elements_sources:\n      - playwright_screenshot:\n          enabled: true\n')
    else:
        text += '  - playwright_screenshot:\n      enabled: true\n'
    config.write_text(text)


def _report_images(out, case):
    report = (out / 'report.html').read_text()
    row = report[report.index(f'>{case}</th>'):]
    return row[:row.index('</tr>', row.index('</tr>') + 1)].count('data:image/jpeg')


def test_repeat_report_shows_each_case_only_its_own_failure_screenshot(tmp_path):
    cases = [('Sign in!', 'Fail'), ('Sign in?', 'Fail')]
    out = _project(tmp_path, 'single', cases, [
        ('Fail', 'Launch App', FIXTURE.as_uri()),
        ('Fail', 'Assert Presence', 'css=#absent', '0'),
    ])
    _with_captures(tmp_path / 'config.yaml')
    assert _launch(tmp_path, 'single', 2) is False

    # Both names save their captures as "failure_Sign in run N".
    assert len(list(out.glob('*-failure_Sign in run 1.jpg'))) == 2
    assert [_report_images(out, f'{name} [run {index}]') for name, _ in cases for index in (1, 2)] == [1, 1, 1, 1]


def test_repeat_report_shows_the_failure_screenshot_of_a_step_that_names_its_device(tmp_path):
    out = _project(tmp_path, 'pool', [], [
        ('Fail', 'Launch App', FIXTURE.as_uri()),
        ('Fail', 'Assert Presence', 'css=#absent', '0'),
    ])
    (tmp_path / 'cases.csv').write_text('test_case,test_step,device\nMissing,Fail,Wide\n')
    _with_captures(tmp_path / 'config.yaml')
    assert run_project(str(tmp_path), repeat=2, use_printer=False) is False

    assert sorted(path.name.split('-failure_')[1] for path in out.glob('*-failure_*.jpg')) == [
        'Missing run 1_Wide.jpg', 'Missing run 2_Wide.jpg']
    assert [_report_images(out, f'Missing [run {index}]') for index in (1, 2)] == [1, 1]


def test_repeat_does_not_blame_a_branch_for_the_time_of_the_branch_it_took(tmp_path):
    quote = FIXTURE.with_name('repeat_quote.html').as_uri()
    out = _project(tmp_path, 'single', [('Quote', 'Review')], [
        ('Review', 'Launch App', quote),
        ('Review', 'Execute Script', "return window.quoteAvailable() ? 'available' : 'unavailable'", 'store_as=readiness'),
        ('Review', 'Condition', '${readiness} == "available"', 'Confirm', 'Wait'),
        ('Review', 'Assert Presence', 'css=#ready', '0'),
        ('Confirm', 'Execute Script', "document.body.insertAdjacentHTML('beforeend', '<p id=\"ready\">Ready</p>')"),
        ('Wait', 'Execute Script', 'const start = performance.now(); while (performance.now() - start < 300) {}'),
    ])
    assert _launch(tmp_path, 'single', 16) is False

    case, = json.loads((out / 'flaky.json').read_text())['flaky']
    assert (case['split']['kind'], case['split']['path'][-1]['keyword']) == ('control_flow', 'Condition')
    # Both branches pass, the waiting one 300 ms slower: the Condition's own time is the branch's, not a cause of it.
    condition = [item for item in case['comparisons_at_split'] if item['kind'] == 'timing'
                 and item['path'][-1]['keyword'] == 'Condition']
    assert condition == []
    assert [item for item in case['causes'] if item.get('path', [{}])[-1].get('keyword') == 'Condition'] == []


def test_repeat_treats_infrastructure_failures_as_unscored(tmp_path):
    from optics_framework.common.runner.flaky_runs import write_flaky_runs

    rows = [
        {'record': 'case', 'schema_version': 1, 'invocation': 'i', 'case': 'Pay', 'case_key': 'k',
         'kind': 'test', 'repeat_index': 1, 'execution_id': 'e1', 'assigned_device': 'd1',
         'code': None, 'status': 'PASS', 'elapsed': 1.0, 'reported': True},
        {'record': 'case', 'schema_version': 1, 'invocation': 'i', 'case': 'Pay', 'case_key': 'k',
         'kind': 'test', 'repeat_index': 2, 'execution_id': 'e2', 'assigned_device': 'd1',
         'code': 'E0201', 'status': 'FAIL', 'elapsed': 1.0, 'reported': True},
        {'record': 'case', 'schema_version': 1, 'invocation': 'i', 'case': 'Pay', 'case_key': 'k',
         'kind': 'test', 'repeat_index': 3, 'execution_id': 'e3', 'assigned_device': 'd1',
         'code': 'E0102', 'status': 'FAIL', 'elapsed': 1.0, 'reported': True},
        {'record': 'case', 'schema_version': 1, 'invocation': 'i', 'case': 'Pay', 'case_key': 'k',
         'kind': 'test', 'repeat_index': 4, 'execution_id': 'e4', 'assigned_device': 'd1',
         'code': 'E0106', 'status': 'FAIL', 'elapsed': 1.0, 'reported': True},
    ]
    trace = tmp_path / 'runs.jsonl'
    trace.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')

    flaky = write_flaky_runs(trace, tmp_path / 'flaky.json')

    case, = flaky
    assert (case['passed'], case['failed'], case['unscored']) == (1, 1, 2)
    assert (case['passing_runs'], case['failing_runs']) == ([1], [2])


def test_repeat_emit_flaky_cases_survives_non_utf8_stdout(monkeypatch):
    from optics_framework.common.runner.event_stream import OutputMode
    from optics_framework.common.runner.flaky_runs import emit_flaky_cases

    raw = io.BytesIO()
    monkeypatch.setattr(sys, 'stdout', io.TextIOWrapper(raw, encoding='ascii'))
    emit_flaky_cases([{
        'case': 'Quote',
        'passed': 2,
        'failed': 2,
        'unscored': 0,
        'split': {'kind': 'screen', 'phase': 'after',
                  'path': [{'module': 'Review', 'occurrence': 1, 'keyword': 'Press Element', 'index': 2}]},
        'causes': [{'kind': 'timing', 'summary': 'slower on fail'}],
    }], OutputMode.PLAIN)

    rendered = raw.getvalue().decode('ascii')
    assert 'Flaky Quote' in rendered
    assert '2/4 failed' in rendered
    assert 'Review' in rendered


def test_repeat_pool_handles_suite_setup_give_back_and_skipped_test_setup(tmp_path):
    out = _project(tmp_path, 'pool', [
        ('Suite Setup', 'CheckEnv'), ('Test Setup', 'BadSetup'), ('Pay', 'NeverRuns'),
    ], [
        ('CheckEnv', 'Launch App', FIXTURE.as_uri()),
        ('CheckEnv', 'Execute Script', "return window.innerWidth < 600 ? 'small' : 'big'", 'store_as=size'),
        ('CheckEnv', 'Condition', '${size} == "small"', 'Missing', 'Ok'),
        ('Ok', 'Assert Presence', 'css=#city', '0'),
        ('Missing', 'Assert Presence', 'css=#missing', '0'),
        ('BadSetup', 'Assert Presence', 'css=#missing', '0'),
        ('NeverRuns', 'Assert Presence', 'css=#city', '0'),
    ])
    assert _launch(tmp_path, 'pool', 2) is False

    rows = [row for row in _rows(out) if row['record'] == 'case' and row['kind'] == 'test']
    assert any(row['status'] == 'NOT_RUN' and row['repeat_index'] in (1, 2) for row in rows)
    report = (out / 'report.html').read_text(encoding='utf-8')
    assert 'gave' in report
