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
                {
                    "config.yaml": (
                        "devices:\n"
                        "  PH1:\n"
                        "    driver_sources:\n"
                        "      - selenium:\n"
                        "          enabled: true\n"
                        "elements_sources: []\n"
                    ),
                    "test_cases/test_cases.csv": "test_case,test_step,device\nCompute Total,Compute,UNKNOWN\n",
                },
                (), {}, None, "E0503", "UNKNOWN", 1, id="unknown_device",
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

    @pytest.mark.parametrize(
        "overrides, kwargs, expected_code, expected_text, cli_status",
        [
            pytest.param({}, {"include": ["Compute Totl"]}, "E0702", "Did you mean 'Compute Total'?", 3, id="bad_selection"),
            pytest.param(
                {"test_cases/test_cases.csv": "test_case,test_step\n"},
                {}, "E0702", "No test cases to run", 1, id="no_test_cases",
            ),
        ],
    )
    def test_pool_start_failures_show_panel_and_exit(
        self, tmp_path, monkeypatch, capsys, overrides, kwargs, expected_code, expected_text, cli_status,
    ):
        from optics_framework.helper import device_pool as device_pool_module

        monkeypatch.setenv("COLUMNS", "400")
        _make_project(
            tmp_path,
            "devices:\n"
            "  A:\n"
            "    driver_sources:\n"
            "      - selenium:\n"
            "          enabled: true\n"
            "elements_sources: []\n",
        )
        (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nCompute Total,Compute\n")
        (tmp_path / "modules" / "modules.csv").write_text(
            "module_name,module_step,param_1,param_2\nCompute,Evaluate,${total},1 + 1\n"
        )
        for rel_path, content in overrides.items():
            (tmp_path / rel_path).write_text(content)

        folder = str(tmp_path)
        for pool_entry in (device_pool_module.pool_main, device_pool_module.dry_run_pool_main):
            with pytest.raises(SystemExit) as stopped:
                pool_entry(folder, ["A"], output=execute_module.OutputMode.NONE, **kwargs)
            assert stopped.value.code == cli_status
            err = capsys.readouterr().err
            assert f"Cannot start: {expected_code}" in err
            assert expected_text in err


def test_misspelled_devices_block_stops_run_and_ignores_unrelated_yaml_files(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("OPTICS_SKIP_PREFLIGHT", "1")
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "config.yaml").write_text(
        "driver_sources:\n  - playwright: {enabled: true}\n"
        "elements_sources:\n  - playwright_find_element: {enabled: true}\n"
        "devices:\n"
        "  PH1:\n    driver_source:\n      - playwright: {enabled: true}\n"
    )
    (bad / "test_cases.csv").write_text("test_case,test_step,device\nT,M,PH1\n")
    (bad / "modules.csv").write_text("module_name,module_step\nM,Close And Terminate App\n")
    bad_dir = str(bad)
    assert execute_module.run_project(bad_dir, use_printer=False) is False
    assert "Cannot start: E0501" in capsys.readouterr().err

    # A valid single-device project with a backup config or unrelated YAML file holding a devices map still runs.
    good = tmp_path / "good"
    (good / "execution_output").mkdir(parents=True)
    (good / "data").mkdir(parents=True)
    (good / "config.yaml").write_text(
        "save_captures: false\n"
        "driver_sources:\n  - playwright: {enabled: true}\n"
        "elements_sources:\n  - playwright_find_element: {enabled: true}\n"
    )
    (good / "execution_output" / "backup.yaml").write_text(
        "devices:\n  PH1:\n    driver_sources:\n      - playwright: {enabled: true}\n"
    )
    (good / "data" / "inventory.yaml").write_text("devices:\n  PH1:\n    owner: qa\n")
    (good / "test_cases.csv").write_text("test_case,test_step,device\nT,M,PH1\n")
    (good / "modules.csv").write_text("module_name,module_step,param_1\nM,Sleep,0\n")
    assert execute_module.run_project(str(good), use_printer=False) is True


class TestWhichFilesAreRead:
    @pytest.mark.parametrize("skipped", [".venv", "venv", "env", "execution_output"])
    def test_skipped_folders_inside_project_are_ignored_across_walkers(self, tmp_path, skipped):
        from optics_framework.helper import generate as generate_module
        from optics_framework.helper import live as live_module
        from optics_framework.helper import project_edit
        from optics_framework.optics import Optics

        cfg = (
            "driver_sources:\n  - appium:\n      enabled: true\n      url: {url}\n"
            "elements_sources:\n  - appium_find_element:\n      enabled: true\n"
        )
        (tmp_path / "test_cases.csv").write_text("test_case,test_step\nTC,Mod\n")
        (tmp_path / "modules.csv").write_text("module_name,module_step\nMod,Launch App\n")
        (tmp_path / "elements.csv").write_text("element_name,element_id\nbtn,own\n")
        (tmp_path / "config.yaml").write_text(cfg.format(url="http://own:4723"))
        (tmp_path / "popup_rules.json").write_text("[]")
        (tmp_path / "icon.png").write_bytes(b"")

        hidden = tmp_path / skipped / "lib" / "site-packages" / "optics_framework" / "samples" / "gmail"
        hidden.mkdir(parents=True)
        (hidden / "test_cases.csv").write_text("test_case,test_step\nGmail,Open\n")
        (hidden / "modules.csv").write_text("module_name,module_step\nOpen,Launch App\n")
        (hidden / "elements.csv").write_text("element_name,element_id\nbtn,sample\n")
        (hidden / "config.yaml").write_text(cfg.format(url="http://sample:4723"))
        (hidden / "popup_rules.json").write_text("[]")
        (hidden / "logo.png").write_bytes(b"")

        tests, modules, elements, _api, _errors, config = execute_module.find_files(str(tmp_path))
        assert [p.split("/")[-1].split("\\")[-1] for p in tests + modules + elements] == [
            "test_cases.csv", "modules.csv", "elements.csv"
        ]
        assert config.driver_sources[0]["appium"].url == "http://own:4723"
        assert list(execute_module.discover_templates(str(tmp_path)).templates) == ["icon.png"]
        assert list(Optics().discover_templates(str(tmp_path)).templates) == ["icon.png"]
        assert execute_module.find_popup_rules(str(tmp_path)) == [str(tmp_path / "popup_rules.json")]
        gen_files = generate_module.find_all_files(str(tmp_path))
        assert all(skipped not in str(v) for v in gen_files.values() if v)
        live_cfg = live_module._load_partial_config(str(tmp_path))
        assert live_cfg.driver_sources[0]["appium"].url == "http://own:4723"
        edited = project_edit.read_project({
            "test_cases.csv": "test_case,test_step\nTC,Mod\n",
            "modules.csv": "module_name,module_step\nMod,Launch App\n",
            f"{skipped}/modules.csv": "module_name,module_step\nOld,Launch App\n",
        })
        assert "Old" not in edited.modules

    def test_a_second_config_warns_with_both_paths(self, tmp_path, internal_log):
        cfg = (
            "driver_sources:\n  - appium:\n      enabled: true\n      url: {url}\n"
            "elements_sources:\n  - appium_find_element:\n      enabled: true\n"
        )
        (tmp_path / "test_cases.csv").write_text("test_case,test_step\nTC,Mod\n")
        (tmp_path / "modules.csv").write_text("module_name,module_step\nMod,Launch App\n")
        (tmp_path / "a_config.yaml").write_text(cfg.format(url="http://first:4723"))
        (tmp_path / "b_config.yaml").write_text(cfg.format(url="http://second:4723"))

        execute_module.find_files(str(tmp_path))

        warnings = [text for level, text in internal_log if level == "WARNING" and "More than one config file" in text]
        assert len(warnings) == 1
        assert "a_config.yaml" in warnings[0]
        assert "b_config.yaml" in warnings[0]
