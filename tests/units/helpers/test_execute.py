from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from optics_framework.common.config_handler import Config, DependencyConfig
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


class TestYamlSectionKeys:
    """A YAML file's sections are read under every key that sorts the file, so no test case is dropped."""

    @pytest.mark.parametrize("test_cases, modules, elements, written_as", [
        ("Test Cases", "Modules", "Elements", "mapping"),
        ("test_cases", "modules", "elements", "mapping"),
        ("TEST-CASES", "MODULES", "ELEMENTS", "mapping"),
        ("testcases", "Modules", "Elements", "list"),
    ], ids=["title case", "snake case", "upper with dash", "list form"])
    def test_every_yaml_test_case_runs_beside_the_csv_ones(self, tmp_path, test_cases, modules, elements, written_as):
        _make_project(tmp_path, _ALL_DISABLED_CONFIG)
        (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nCSV Test,Add One\n")
        (tmp_path / "modules" / "modules.csv").write_text("module_name,module_step\n")
        sections = {
            test_cases: {"YAML Test": ["Add One"]},
            modules: {"Add One": ['Evaluate ${total} "${start} + 1"']},
            elements: {"start": "1"},
        }
        if written_as == "list":
            sections = {key: [{name: value} for name, value in entries.items()] for key, entries in sections.items()}
        (tmp_path / "suite.yaml").write_text(yaml.safe_dump(sections, sort_keys=False))

        assert execute_module.run_project(str(tmp_path), use_printer=False) is True
        report = (tmp_path / "execution_output" / "junit_output.xml").read_text()
        assert 'name="CSV Test"' in report
        assert 'name="YAML Test"' in report

    def test_a_section_under_two_keys_is_read_whole_and_a_repeated_name_keeps_the_later_one(self, tmp_path):
        _make_project(tmp_path, _ALL_DISABLED_CONFIG)
        (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\n")
        (tmp_path / "modules" / "modules.csv").write_text("module_name,module_step\n")
        sections = {
            "Test Cases": {"First": ["Passes"], "Twice": ["Fails"]},
            "test_cases": {"Second": ["Passes"], "Twice": ["Passes"]},
            "Modules": {"Passes": ['Evaluate ${total} "1 + 1"'], "Fails": ['Evaluate ${total} "1 +"']},
        }
        (tmp_path / "suite.yaml").write_text(yaml.safe_dump(sections, sort_keys=False))

        assert execute_module.run_project(str(tmp_path), use_printer=False) is True
        report = (tmp_path / "execution_output" / "junit_output.xml").read_text()
        for name in ("First", "Second", "Twice"):
            assert report.count(f'<testcase name="{name}"') == 1


class TestPartialConfigIsNamed:

    @pytest.mark.parametrize("config_text, warned", [
        ("driver_sources:\n  - selenium:\n      enabled: false\n", True),
        ("elements_sources:\n  - selenium_find_element:\n      enabled: false\n", True),
        ("element_sources:\n  - selenium_find_element:\n      enabled: false\n", True),
        (_ALL_DISABLED_CONFIG, False),
    ])
    def test_a_skipped_config_is_named_and_an_api_file_is_not(self, tmp_path, monkeypatch, internal_log, config_text, warned):
        project = tmp_path / "project"
        project.mkdir()
        _make_project(project, config_text)
        (project / "modules" / "modules.csv").write_text(
            "module_name,module_step,param_1,param_2\nLaunch App,Evaluate,total,1 + 1\n"
        )
        (project / "api.yaml").write_text("api:\n  collections: {}\n")
        monkeypatch.chdir(tmp_path)

        assert execute_module.run_project(str(project), use_printer=False) is True
        named = [text for level, text in internal_log if level == "WARNING" and "is not read as the config" in text]
        assert named == ([f"{project / 'config.yaml'} is not read as the config: a config needs driver_sources and "
                          "elements_sources (or its alias element_sources); add the one that is missing, an empty list works. "
                          "With no config, the run uses the default settings and writes execution_output/ to the current folder."]
                         if warned else [])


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
    @pytest.mark.parametrize(
        "entry",
        [execute_module.run_project, execute_module.execute_main, execute_module.dryrun_main],
        ids=["run_project", "execute", "dry_run"],
    )
    def test_the_error_names_the_bad_field_and_value(self, tmp_path, monkeypatch, capsys, entry, config, rules_file, expected):
        monkeypatch.setenv("COLUMNS", "400")
        _make_project(tmp_path, _APPIUM_CONFIG + (yaml.safe_dump(config) if config else ""))
        if rules_file is not None:
            (tmp_path / "popup_rules.json").write_text(json.dumps(rules_file))
        folder = str(tmp_path)
        if entry is execute_module.run_project:
            assert entry(folder, use_printer=False) is False
        else:
            with pytest.raises(SystemExit) as stopped:
                entry(folder, use_printer=False)
            assert stopped.value.code == 1
        shown = capsys.readouterr().err
        assert "Cannot start: E0501" in shown
        for text in expected:
            assert text in shown


class TestPreSessionStartFailures:

    @pytest.mark.parametrize(
        "overrides, remove_paths, kwargs, missing_subdir, expected_code, expected_text, cli_status",
        [
            pytest.param({}, (), {}, "nope", "E0501", "Invalid project folder", 1, id="missing_folder"),
            pytest.param({}, ("modules/modules.csv",), {}, None, "E0501", "Missing required files", 1, id="missing_modules"),
            pytest.param(
                {"test_cases/test_cases.csv": "test_case,test_step\n"},
                (), {}, None, "E0702", "No test cases to run", 1, id="no_test_cases",
            ),
            pytest.param(
                {}, (), {"include": ["Compute Totl"]}, None, "E0702", "Did you mean 'Compute Total'?", 3, id="bad_selection",
            ),
            pytest.param(
                {"modules/modules.csv": "module_name,module_step\nCompute,Launch App,\n"},
                (), {}, None, "E0104", "No driver enabled", 1, id="no_driver",
            ),
            pytest.param(
                {"config.yaml": "driver_sources:\n  - no_such_driver:\n      enabled: true\nelements_sources: []\n"},
                (), {}, None, "E0601", "no_such_driver", 1, id="unknown_driver",
            ),
            pytest.param(
                {"elements.csv": "Element_Name,Element_Locator\nBtn,//button\n"},
                (), {}, None, "E0503", "Element_ID", 1, id="bad_elements",
            ),
            pytest.param(
                {"apis.yaml": "api:\n  collections: bad\n"},
                (), {}, None, "E0503", "Invalid API data structure", 1, id="bad_api",
            ),
        ],
    )
    def test_start_failures_return_false_for_run_project_and_exit_for_cli(
        self, tmp_path, monkeypatch, capsys, overrides, remove_paths, kwargs, missing_subdir,
        expected_code, expected_text, cli_status,
    ):
        monkeypatch.setenv("COLUMNS", "400")
        _make_project(tmp_path, _ALL_DISABLED_CONFIG)
        (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nCompute Total,Compute\n")
        (tmp_path / "modules" / "modules.csv").write_text(
            "module_name,module_step,param_1,param_2\nCompute,Evaluate,${total},1 + 1\n"
        )
        for rel_path, content in overrides.items():
            (tmp_path / rel_path).write_text(content)
        for rel_path in remove_paths:
            (tmp_path / rel_path).unlink()

        folder = str(tmp_path / missing_subdir) if missing_subdir else str(tmp_path)
        assert execute_module.run_project(folder, use_printer=False, **kwargs) is False
        err = capsys.readouterr().err
        assert f"Cannot start: {expected_code}" in err
        assert expected_text in err

        for cli_entry in (execute_module.execute_main, execute_module.dryrun_main):
            with pytest.raises(SystemExit) as stopped:
                cli_entry(folder, use_printer=False, **kwargs)
            assert stopped.value.code == cli_status
            cli_err = capsys.readouterr().err
            assert f"Cannot start: {expected_code}" in cli_err
            assert expected_text in cli_err

    def test_startup_error_preserves_cause_chain(self, tmp_path):
        _make_project(tmp_path, _ALL_DISABLED_CONFIG)
        (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nTC One,Compute\n")
        (tmp_path / "modules" / "modules.csv").write_text(
            "module_name,module_step,param_1,param_2\nCompute,Evaluate,${total},1 + 1\n"
        )
        (tmp_path / "apis.yaml").write_text("api:\n  collections: bad\n")
        args = execute_module.RunnerArgs(folder_path=str(tmp_path), use_printer=False)
        with pytest.raises(execute_module.OpticsError) as exc:
            execute_module.ExecuteRunner(args)
        assert exc.value.code.value == "E0503"
        assert isinstance(exc.value.__cause__, ValueError)

    def test_unparsable_api_yaml_is_skipped_by_discovery(self, tmp_path):
        _make_project(tmp_path, _ALL_DISABLED_CONFIG)
        (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nTC One,Compute\n")
        (tmp_path / "modules" / "modules.csv").write_text(
            "module_name,module_step,param_1,param_2\nCompute,Evaluate,${total},1 + 1\n"
        )
        (tmp_path / "broken_api.yaml").write_text("api: [unclosed\n")
        assert execute_module.run_project(str(tmp_path), use_printer=False) is True


def _config_for(driver: str, **dep_kwargs) -> Config:
    return Config(driver_sources=[{driver: DependencyConfig(enabled=True, **dep_kwargs)}])


class TestProbeTcp:

    @pytest.mark.parametrize("url", [None, "", "   ", "http://:4723/wd/hub"])
    def test_missing_or_unparseable_url_returns_false(self, url):
        assert execute_module._probe_tcp(url, default_port=4723) is False


def _fake_adb_run(stdout):
    def _run(*args, **kwargs):
        return SimpleNamespace(stdout=stdout)
    return _run


class TestAdbDeviceCount:

    def test_ignores_offline_entries(self):
        stdout = "List of devices attached\nemulator-5554\toffline\n"
        with patch.object(execute_module.shutil, "which", return_value="/usr/bin/adb"), \
                patch.object(execute_module.subprocess, "run", _fake_adb_run(stdout)):
            assert execute_module._adb_device_count() == 0


class TestPreflightGate:
    def test_appium_unreachable_names_the_fix(self):
        config = _config_for("appium", url="http://127.0.0.1:9999")
        with patch.object(execute_module, "_probe_tcp", return_value=False):
            problem = execute_module._preflight(config, folder_path="/proj")
        assert problem.reason == "E0102: No Appium server reachable at http://127.0.0.1:9999."
        assert "Start one in another terminal:  appium" in problem.lines
        assert "Then re-run:  optics execute /proj" in problem.lines

    def test_android_without_devices_is_a_problem(self):
        config = _config_for("appium", capabilities={"platformName": "Android"})
        with patch.object(execute_module, "_probe_tcp", return_value=True), \
                patch.object(execute_module, "_adb_device_count", return_value=0):
            problem = execute_module._preflight(config)
        assert problem.reason == "E0102: No Android device/emulator attached (adb reports none)."
        assert "then check:  adb devices" in problem.lines

    def test_android_without_adb_is_a_problem(self):
        config = _config_for("appium", capabilities={"platformName": "android"})
        with patch.object(execute_module, "_probe_tcp", return_value=True), \
                patch.object(execute_module, "_adb_device_count", return_value=None):
            problem = execute_module._preflight(config)
        assert problem.reason == "E0102: Android run requested, but the adb tool was not found."
        assert any("platform-tools" in line for line in problem.lines)

    def test_selenium_unreachable_names_the_server(self):
        config = _config_for("selenium", url="http://localhost:4444/wd/hub")
        with patch.object(execute_module, "_probe_tcp", return_value=False):
            problem = execute_module._preflight(config)
        assert problem.reason == "E0102: No Selenium/WebDriver server reachable at http://localhost:4444/wd/hub."
