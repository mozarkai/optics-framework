"""Which failure captures the report shows under each case, from a real JUnit report and capture files."""

from datetime import datetime, timedelta
from xml.etree import ElementTree

import pytest

from optics_framework.helper.pool_report import PoolRun, write_report

START = datetime.now().astimezone().replace(microsecond=0)


def _stamp(moment: datetime) -> str:
    return moment.strftime('%Y-%m-%dT%H-%M-%S-%f')


def _run(tmp_path, cases):
    suites = ElementTree.Element('testsuites')
    suite = ElementTree.SubElement(suites, 'testsuite', name='Shop')
    for name, offset in cases:
        case = ElementTree.SubElement(suite, 'testcase', name=name, status='FAIL', time='0.40', kind='test',
                                      timestamp=(START + timedelta(seconds=offset)).isoformat(timespec='milliseconds'))
        ElementTree.SubElement(case, 'failure', message='not on the screen', code='E0201')
    return PoolRun(project='Shop', devices=[], split=False, elapsed=1.0, suites=suites, notes={}, output_dir=tmp_path,
                   repeat=2, solo=True)


def _shown(report: str, case: str) -> tuple[int, list[str]]:
    row = report[report.index(f'>{case}</th>'):]
    row = row[:row.index('</tr>', row.index('</tr>') + 1)]
    links = sorted(part.split('"')[0] for part in row.split('href="')[1:] if '.html' in part.split('"')[0])
    return row.count('data:image/jpeg'), links


@pytest.mark.parametrize(('taken', 'expected'), [
    # The first case's capture, 5 ms before the second case starts.
    ({'first': 0.495}, {'Sign in!': (1, 1), 'Sign in?': (0, 0)}),
    ({'second': 0.6}, {'Sign in!': (0, 0), 'Sign in?': (1, 1)}),
    ({'first': 0.2, 'second': 0.9}, {'Sign in!': (1, 1), 'Sign in?': (1, 1)}),
], ids=['just before the next case', 'second case', 'both'])
def test_a_capture_label_two_cases_share_goes_to_the_case_that_was_running(tmp_path, taken, expected):
    offsets = {'first': 0.0, 'second': 0.5}
    for which, after in taken.items():
        stem = f'{_stamp(START + timedelta(seconds=after))}-failure_Sign in'
        (tmp_path / f'{stem}.jpg').write_bytes(which.encode())
        (tmp_path / f'{stem}.html').write_text(which)

    write_report(_run(tmp_path, [('Sign in!', offsets['first']), ('Sign in?', offsets['second'])]))

    report = (tmp_path / 'report.html').read_text()
    assert {case: (images, len(links)) for case in expected for images, links in [_shown(report, case)]} == expected


@pytest.mark.parametrize(('cases', 'expected'), [
    ([('Sign in!', 0.0), ('Sign in?', 0.5)], {'Sign in!': (0, 0), 'Sign in?': (0, 0)}),
    ([('Sign in!', 0.0)], {'Sign in!': (1, 1)}),
], ids=['label shared', 'label its own'])
def test_a_capture_without_a_time_is_shown_only_when_its_label_names_one_case(tmp_path, cases, expected):
    for suffix in ('jpg', 'html'):
        (tmp_path / f'saved-failure_Sign in.{suffix}').write_bytes(b'capture')

    write_report(_run(tmp_path, cases))

    report = (tmp_path / 'report.html').read_text()
    assert {case: (images, len(links)) for case in expected for images, links in [_shown(report, case)]} == expected
