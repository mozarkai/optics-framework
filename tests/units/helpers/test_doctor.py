from __future__ import annotations

import io
import logging
import os

import pytest

from optics_framework.common.logging_config import execution_logger, internal_logger, logging_manager
from optics_framework.helper import doctor, project_config

IOS_ANSWERS = {
    "platform": "ios",
    "device_name": "iPhone 15",
    "platform_name": "iOS",
    "bundle_id": "com.example.app",
    "appium_url": "http://127.0.0.1:4723",
    "ocr": False,
    "log_level": "INFO",
}


DEVICES_CONFIG = """\
elements_sources:
  - appium_find_element: {enabled: true}
  - playwright_find_element: {enabled: true}
devices:
  PH1:
    driver_sources:
      - appium:
          enabled: true
          url: 'http://hub-a.test:4444'
          capabilities: {platformName: Android, deviceName: pixel, udid: PIXEL1, appPackage: com.example.app, appActivity: .Main}
  TAB:
    driver_sources:
      - appium:
          enabled: true
          url: 'http://hub-b.test:4723'
          capabilities: {platformName: iOS, deviceName: ipad, udid: IPAD1}
  WEB:
    driver_sources:
      - playwright: {enabled: true, capabilities: {browser: chromium}}
  GRID:
    driver_sources:
      - playwright: {enabled: true, url: 'ws://grid.test/playwright'}
"""


PLAYWRIGHT_CONFIG = """\
driver_sources:
  - playwright: {enabled: true, capabilities: {browser: chromium}}
elements_sources:
  - playwright_find_element: {enabled: true}
file_log: true
"""


def _logging_state() -> list:
    return [(list(logger.handlers), logger.level) for logger in (internal_logger, execution_logger)] + [
        logging_manager.internal_console_handler.level]


def _write_config(tmp_path, answers=None, raw=None) -> str:
    folder = str(tmp_path / "demo")
    os.makedirs(folder, exist_ok=True)
    text = raw if raw is not None else project_config.render_project_config(answers or IOS_ANSWERS)
    with open(os.path.join(folder, "config.yaml"), "w", encoding="utf-8") as fh:
        fh.write(text)
    return folder


class TestValidateProject:
    def test_a_devices_project_gets_the_rows_of_each_device(self, tmp_path):
        rows = {row.name: row.status for row in doctor.validate_project(_write_config(tmp_path, raw=DEVICES_CONFIG))}
        assert rows == {
            "PH1: driver": "ok", "PH1: appium element source": "ok", "PH1: appium settings": "ok",
            "TAB: driver": "ok", "TAB: appium element source": "ok", "TAB: appium settings": "fail",
            "WEB: driver": "ok", "WEB: playwright element source": "ok", "WEB: playwright settings": "ok",
            "GRID: driver": "ok", "GRID: playwright element source": "ok", "GRID: playwright settings": "warn",
        }

    @pytest.mark.parametrize(("devices", "row", "status", "detail", "runnable"), [
        ("devices: {PH1: {driver_sources: [{appium: {enabled: true}}], values: {pin: 1234}}}", "config: file", "fail",
         "devices.PH1.values.pin: put the value in quotes", False),
        ("devices: [pixel, iphone]", "config: devices", "info", "not a devices block", True),
    ], ids=["a block that the config refuses", "a devices key of the project's own"])
    def test_a_devices_key_gets_its_own_row(self, tmp_path, devices, row, status, detail, runnable):
        raw = project_config.render_project_config(IOS_ANSWERS) + devices + "\n"
        rows = {shown.name: shown for shown in doctor.validate_project(_write_config(tmp_path, raw=raw))}
        assert (rows[row].status, detail in rows[row].detail) == (status, True)
        assert ("config: project" in rows) is runnable

    @pytest.mark.parametrize(("test_cases", "modules", "status", "detail"), [
        ("T,M", "M,Evaluate,y,1", "ok", "optics dry_run passes 1 test case(s)"),
        ("T,M", "M,Evaluate,y,1\nM,,x", "ok", "optics dry_run passes 1 test case(s)"),
        ("T,Nope", "M,Evaluate,y,1", "fail", "'Nope' is not a keyword or a module. (test case T, module Nope)"),
        ("T,M", "M,Bogus Keyword,x,", "fail", "'Bogus Keyword' is not a keyword. (test case T, module M)"),
        ("T,M", "M,Evaluate,y,${nope}", "fail",
         "${nope} is not defined in the project's elements (test case T, module M)"),
        ("T,M\nU,M", "M,Evaluate,y,1,a,b", "fail",
         "Evaluate cannot take these params: too many positional arguments (test case T, module M); "
         "1 more test case(s) fail"),
        # The byte that is not UTF-8 sits past the first 8 KB, which is all the encoding check reads.
        ("T,M", "M,Evaluate,y,1\n" * 600 + "M,Evaluate,y,\udcff", "fail",
         "optics dry_run cannot read a project file that is not UTF-8"),
        ("", "", None, None),
    ], ids=["steps that run", "a row with no step, which the run skips with a warning", "a module that is not defined",
            "a keyword that does not exist", "a name that is not defined", "too many params, in two test cases", "a steps file that is not UTF-8",
            "a new project with no test case"])
    def test_the_steps_are_checked_as_optics_dry_run_checks_them(self, tmp_path, capsys, test_cases, modules, status,
                                                                 detail):
        reports = tmp_path / "demo" / "reports"
        folder = _write_config(tmp_path, raw=PLAYWRIGHT_CONFIG + f"json_log: true\njson_path: '{reports / 'logs.json'}'\n"
                                                                  f"log_path: '{reports / 'run.log'}'\nlog_level: WARNING\n")
        reports.mkdir()
        with open(os.path.join(folder, "test_cases.csv"), "w", encoding="utf-8") as fh:
            fh.write(f"test_case,test_step\n{test_cases}\n")
        with open(os.path.join(folder, "modules.csv"), "w", encoding="utf-8", errors="surrogateescape") as fh:
            fh.write(f"module_name,module_step,param_1,param_2,param_3,param_4\n{modules}\n")
        # A process that already ran a project: its loggers log DEBUG, into a log of that earlier run.
        earlier_run = [logging.StreamHandler(io.StringIO()) for _ in range(2)]
        levels = [internal_logger.level, execution_logger.level]
        for logger, handler in zip((internal_logger, execution_logger), earlier_run):
            logger.setLevel(logging.DEBUG)
            logger.addHandler(handler)
        logging_before = _logging_state()
        try:
            rows = {row.name: row for row in doctor.validate_project(folder)}
            assert _logging_state() == logging_before
            assert [handler.stream.getvalue() for handler in earlier_run] == ["", ""]
        finally:
            for logger, handler, level in zip((internal_logger, execution_logger), earlier_run, levels):
                logger.removeHandler(handler)
                logger.setLevel(level)
        steps = rows.get("project: steps")
        assert (steps and (steps.status, steps.detail)) == (status and (status, detail))
        assert sorted(os.listdir(folder)) == ["config.yaml", "modules.csv", "reports", "test_cases.csv"]
        assert os.listdir(reports) == []
        # Doctor prints only its own report, so the dry run's logs must not reach the terminal.
        assert capsys.readouterr() == ("", "")

    @pytest.mark.parametrize("make_unreadable", [
        pytest.param(lambda path: os.chmod(path, 0), id="a file this account cannot open",
                     marks=pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0,
                                              reason="Windows and root can read a file whose mode is 0")),
        pytest.param(lambda path: path.write_bytes(b'{"app": "caf\xe9"}'), id="a file that is not UTF-8"),
    ])
    def test_an_event_file_the_run_cannot_read_leaves_the_steps_checked(self, tmp_path, make_unreadable):
        events = tmp_path / "events.json"
        events.write_text("{}", encoding="utf-8")
        make_unreadable(events)
        folder = _write_config(tmp_path, raw=PLAYWRIGHT_CONFIG + f"event_attributes_json: '{events}'\n")
        with open(os.path.join(folder, "test_cases.csv"), "w", encoding="utf-8") as fh:
            fh.write("test_case,test_step\nT,M\n")
        with open(os.path.join(folder, "modules.csv"), "w", encoding="utf-8") as fh:
            fh.write("module_name,module_step,param_1,param_2\nM,Evaluate,y,1\n")
        steps = {row.name: row for row in doctor.validate_project(folder)}["project: steps"]
        assert (steps.status, steps.detail) == ("ok", "optics dry_run passes 1 test case(s)")
