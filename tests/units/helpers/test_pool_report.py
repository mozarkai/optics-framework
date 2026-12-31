"""Which failure captures the report shows under each case, from a real JUnit report and capture files."""

from contextlib import nullcontext
from datetime import datetime, timedelta
from types import SimpleNamespace
from urllib.parse import unquote
from xml.etree import ElementTree

import pytest

from optics_framework.common import utils
from optics_framework.common.runner.test_runnner import Runner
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


def test_a_capture_an_earlier_run_left_in_the_output_folder_is_not_shown(tmp_path):
    for name, after in (('earlier', -60.0), ('this run', 0.2)):
        stem = f'{_stamp(START + timedelta(seconds=after))}-failure_Checkout'
        (tmp_path / f'{stem}.jpg').write_bytes(name.encode())
        (tmp_path / f'{stem}.html').write_text(name)

    write_report(_run(tmp_path, [('Checkout', 0.0)]))

    images, links = _shown((tmp_path / 'report.html').read_text(), 'Checkout')
    assert (images, links) == (1, [f"{_stamp(START + timedelta(seconds=0.2))}-failure_Checkout.html"])


def test_cases_named_in_any_script_each_keep_their_own_capture(tmp_path):
    # काल and कल differ only by a vowel sign, a mark that no letter class holds; the last two names fill more than a
    # file name's 255 bytes and differ only at their end.
    cases = [('登录失败', 0.0), ('Café', 0.1), ('Оплата', 0.2), ('काल', 0.3), ('कल', 0.4), ('नमस्ते', 0.5),
             ('登录失败' * 20, 0.6), ('登录失败' * 19 + '登录成功', 0.7)]
    taken = _stamp(START + timedelta(seconds=0.9))
    for name, _ in cases:
        utils.save_page_source_file(f'<html><body>{name}</body></html>', f'failure_{name}', str(tmp_path), taken)

    write_report(_run(tmp_path, cases))

    report = (tmp_path / 'report.html').read_text(encoding='utf-8')
    for name, _ in cases:
        _, links = _shown(report, name)
        assert len(links) == 1
        assert name in (tmp_path / unquote(links[0])).read_text(encoding='utf-8')
    short = [unquote(_shown(report, name)[1][0]) for name, _ in cases[:6]]
    assert short == [f'{taken}-failure_{name}.html' for name, _ in cases[:6]]


def test_an_ascii_label_that_still_fits_in_the_file_name_is_kept():
    # failure_ plus 193 letters is 201 bytes. With the stamp and .html that is 233, which a 200-byte cap used to hash.
    fitting = "failure_" + "A" * 193
    stamp = "2000-01-01T00-00-00-000000"
    assert utils.capture_file_label(fitting) == fitting
    assert len(f"{stamp}-{fitting}.html".encode()) == 233

    too_long = "A" * 400
    shortened = utils.capture_file_label(too_long)
    other = utils.capture_file_label(too_long[:-1] + "B")
    assert shortened != too_long
    assert shortened != other
    for extension in ("html", "jpg", "xml"):
        assert len(f"{stamp}-{shortened}.{extension}".encode()) <= 255


@pytest.mark.parametrize('solo', [True, False], ids=['repeat run', 'pool run'])
def test_a_long_case_name_on_a_device_keeps_its_capture(tmp_path, monkeypatch, solo):
    # The runner names the files failure_<case>_<device>. A repeat report does not know the device and looks for
    # failure_<case>_*, so a name shortened to fit 255 bytes must still start with what the report looks for. The
    # ASCII name only passes the limit once the device is added; the last two differ only at their end.
    cases = [('A' * 212, 0.0), ('登' * 100, 0.1), ('登' * 99 + '录', 0.2)]
    folder = tmp_path if solo else tmp_path / 'phone'
    folder.mkdir(exist_ok=True)
    runner = Runner.__new__(Runner)
    runner.session = SimpleNamespace(idle=SimpleNamespace(busy=lambda _: nullcontext()))
    runner._screens = lambda: [('phone', None)]
    runner._capture_dir = lambda _: str(folder)
    runner._strategy_manager = lambda _: SimpleNamespace(
        capture_screenshot=lambda: None, pagesource_strategies=[True], capture_pagesource=lambda: (page, None))
    for name, offset in cases:
        page = f'<html><body>{name}</body></html>'
        monkeypatch.setattr(utils, 'capture_time_stamp', lambda offset=offset: _stamp(START + timedelta(seconds=offset + 0.05)))
        runner._capture_failure_artifacts(name)
    run = _run(tmp_path, cases)
    if not solo:
        run.suites.find('testsuite').set('id', 'phone')
        run.devices, run.solo, run.repeat = ['phone'], False, 1

    write_report(run)

    report = (tmp_path / 'report.html').read_text(encoding='utf-8')
    for name, _ in cases:
        _, links = _shown(report, name)
        assert len(links) == 1
        assert name in (tmp_path / unquote(links[0])).read_text(encoding='utf-8')
    assert all(len(path.name.encode()) <= 255 for path in folder.iterdir())
