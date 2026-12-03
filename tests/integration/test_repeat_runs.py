"""Repeat a real project with the same Chrome channel used for the CLI proof."""

import csv
import json
import signal
import subprocess
import sys
from collections import Counter
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
            if self.server.release_quote.wait(10):
                try:
                    self.wfile.write(b'ok')
                except (BrokenPipeError, ConnectionResetError):
                    pass
            return
        body = FIXTURE.read_bytes()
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


@pytest.mark.skipif(sys.platform == 'win32', reason='Send a POSIX signal to the executing subprocess')
def test_stopping_a_repeat_reports_the_interrupted_step_and_pending_attempts(tmp_path):
    with _quote_server() as (site, requested):
        out = _project(tmp_path, 'single', [('Probe', 'UI')], [
            ('UI', 'Launch App', site),
            ('UI', 'Execute Script', "return fetch('/quote?held=1').then(response => response.text())"),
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
    assert [(row['path'][-1]['keyword'], row['status'], row['code']) for row in steps] == [
        ('Launch App', 'PASS', None), ('Execute Script', 'ERROR', 'E0706'),
    ]
    assert steps[-1]['after'] is None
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
        ('Review', 'Execute Script', "return window.quoteReady ? 'available' : 'unavailable'", 'store_as=readiness'),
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
        ('Review', 'Execute Script', "return window.showEstimate ? 'estimate' : 'receipt'", 'store_as=panel'),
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
