from __future__ import annotations

import asyncio
import json
import signal

import pytest
import yaml

from optics_framework.helper import execute as execute_module


def _make_project(tmp_path, config_text):
    (tmp_path / "test_cases").mkdir()
    (tmp_path / "modules").mkdir()
    (tmp_path / "test_cases" / "test_cases.csv").write_text(
        "test_case,test_step\nTC One,Launch App\n"
    )
    (tmp_path / "modules" / "modules.csv").write_text(
        "module_name,module_step\nLaunch App,Launch App,\n"
    )
    (tmp_path / "config.yaml").write_text(config_text)


_ALL_DISABLED_CONFIG = """\
driver_sources:
  - selenium:
      enabled: false
      capabilities: {}
elements_sources:
  - selenium_find_element:
      enabled: false
      capabilities: {}
"""


class TestNoEnabledDriverGate:

    def test_driver_free_suite_runs_without_a_driver(self, tmp_path):
        _make_project(tmp_path, _ALL_DISABLED_CONFIG)
        (tmp_path / "test_cases" / "test_cases.csv").write_text(
            "test_case,test_step\nTC One,Compute Total\n"
        )
        (tmp_path / "modules" / "modules.csv").write_text(
            "module_name,module_step,param_1,param_2\n"
            "Compute Total,Evaluate,total,1 + 1\n"
        )
        assert execute_module.run_project(str(tmp_path), use_printer=False) is True


_APPIUM_CONFIG = """\
driver_sources:
  - appium:
      enabled: true
      url: http://127.0.0.1:1
      capabilities:
        platformName: Android
elements_sources:
  - appium_find_element:
      enabled: true
      capabilities: {}
"""
_RULE = {"name": "Rate Us", "detect": {"text_contains": ["rate us"]}, "action": {"type": "tap", "target": "Later"}}
_SWIPE = {**_RULE, "action": {"type": "swipe", "target": "Later"}}


class TestInvalidPopupSettingsStopTheRunBeforeAnySession:

    @pytest.mark.parametrize("config, rules_file, expected", [
        ({"popup_rules": [_SWIPE]}, None, ["popup_rules['Rate Us'].action.type", "'swipe'"]),
        ({"popup_rules": [{k: v for k, v in _RULE.items() if k != "detect"}]}, None,
         ["popup_rules['Rate Us'].detect", "Field required"]),
        ({"popup_rules": [{**_RULE, "check": "sometimes"}]}, None, ["popup_rules['Rate Us'].check", "'sometimes'"]),
        ({"permissions": {"camera": "yes_please"}}, None, ["permissions.camera", "'yes_please'"]),
        ({"permissions": {"telepathy": "allow"}}, None, ["Unknown permission 'telepathy'"]),
        ({}, [_SWIPE], ["popup_rules.json", "popup_rules['Rate Us'].action.type", "'swipe'"]),
    ], ids=["unknown action", "missing detect", "wrong check", "permission value", "permission name", "rules file"])
    @pytest.mark.parametrize("entry", [execute_module.run_project, execute_module.dryrun_main], ids=["execute", "dry_run"])
    def test_the_error_names_the_bad_field_and_value(self, tmp_path, monkeypatch, capsys, entry, config, rules_file, expected):
        monkeypatch.setenv("COLUMNS", "400")
        _make_project(tmp_path, _APPIUM_CONFIG + (yaml.safe_dump(config) if config else ""))
        if rules_file is not None:
            (tmp_path / "popup_rules.json").write_text(json.dumps(rules_file))
        folder = str(tmp_path)
        with pytest.raises(SystemExit) as stopped:
            entry(folder, use_printer=False)
        shown = capsys.readouterr().err
        assert stopped.value.code == 1
        assert "Cannot start: E0501" in shown
        for text in expected:
            assert text in shown


@pytest.mark.parametrize("stop", [name for name in ("SIGINT", "SIGTERM", "SIGBREAK") if hasattr(signal, name)])
def test_a_stopped_run_gives_its_caller_back_the_stop_handlers_it_had(stop):
    """An in-process caller of a run that was stopped keeps its own handlers for Ctrl-C, SIGTERM and Ctrl-Break: a
    pytest session or an SDK script must still be stoppable after it."""
    def caller(_signum, _frame):
        """The caller's own handler; the run's stop must not leave it replaced."""

    stops = execute_module._STOP_SIGNALS
    before = {each: signal.signal(each, caller) for each in stops}

    async def stopped_run():
        signal.raise_signal(getattr(signal, stop))
        # Nothing sets this event: the run waits until its stop ends it.
        await asyncio.Event().wait()

    run = stopped_run()
    try:
        with pytest.raises((KeyboardInterrupt, SystemExit)):
            execute_module.run_until_stopped(run)
        after = [signal.getsignal(each) for each in stops]
    finally:
        for each, earlier in before.items():
            signal.signal(each, earlier)
    assert after == [caller] * len(stops)
