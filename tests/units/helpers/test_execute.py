from __future__ import annotations

import asyncio
import json
import os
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


def test_misspelled_devices_block_stops_run_and_ignores_unrelated_yaml_files(tmp_path, monkeypatch):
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
    with pytest.raises(SystemExit) as exited:
        execute_module.run_project(bad_dir, use_printer=False)
    assert exited.value.code != 0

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

    def test_live_and_generate_warn_with_both_paths_on_duplicate_configs(self, tmp_path, internal_log):
        from optics_framework.helper import generate as generate_module
        from optics_framework.helper import live as live_module

        cfg = (
            "driver_sources:\n  - appium:\n      enabled: false\n      url: {url}\n"
            "elements_sources:\n  - appium_find_element:\n      enabled: false\n"
        )
        (tmp_path / "test_cases.csv").write_text("test_case,test_step\nTC,Mod\n")
        (tmp_path / "modules.csv").write_text("module_name,module_step\nMod,Sleep,0\n")
        (tmp_path / "elements.csv").write_text("element_name,element_id\nbtn,own\n")
        (tmp_path / "a_config.yaml").write_text(cfg.format(url="http://first:4723"))
        (tmp_path / "b_config.yaml").write_text(cfg.format(url="http://second:4723"))
        (tmp_path / "venv").mkdir()
        (tmp_path / "venv" / "config.yaml").write_text(cfg.format(url="http://ignored:4723"))

        controller = live_module.LiveController(str(tmp_path))
        try:
            assert controller.config.driver_sources[0]["appium"].url == "http://second:4723"
        finally:
            controller.teardown()
        live_warnings = [t for lvl, t in internal_log if lvl == "WARNING" and "More than one config file" in t]
        assert live_warnings
        assert all("a_config.yaml" in w and "b_config.yaml" in w and "venv" not in w for w in live_warnings)

        internal_log.clear()
        generate_module.generate_test_file(str(tmp_path), framework="pytest")
        gen_warnings = [t for lvl, t in internal_log if lvl == "WARNING" and "More than one config file" in t]
        assert len(gen_warnings) == 1
        assert "a_config.yaml" in gen_warnings[0]
        assert "b_config.yaml" in gen_warnings[0]
        generated = (tmp_path / "generated" / "Tests" / f"test_{tmp_path.name}.py").read_text(encoding="utf-8")
        assert "http://second:4723" in generated
        assert "http://first:4723" not in generated

    def test_live_ignores_partial_config_when_full_config_exists(self, tmp_path, internal_log):
        from optics_framework.helper import live as live_module

        (tmp_path / "config.yaml").write_text(
            "driver_sources:\n  - appium:\n      enabled: false\n      url: http://main:4723\nelements_sources: []\n"
        )
        (tmp_path / "z_logging.yaml").write_text("log_level: DEBUG\n")

        controller = live_module.LiveController(str(tmp_path))
        try:
            assert controller.config.driver_sources[0]["appium"].url == "http://main:4723"
        finally:
            controller.teardown()
        warnings = [t for lvl, t in internal_log if lvl == "WARNING" and "More than one config file" in t]
        assert warnings == []

    def test_generate_keeps_suite_sections_when_yaml_also_holds_config(self, tmp_path):
        from optics_framework.helper import generate as generate_module

        (tmp_path / "suite.yaml").write_text(
            "driver_sources:\n  - appium:\n      enabled: false\n      url: http://suite:4723\n"
            "elements_sources: []\n"
            "Elements:\n  btn: own\n"
            "Modules:\n  Mod:\n    - Sleep 0\n"
            "Test Cases:\n  Smoke:\n    - Mod\n"
        )
        generate_module.generate_test_file(str(tmp_path), framework="pytest")
        generated = (tmp_path / "generated" / "Tests" / f"test_{tmp_path.name}.py").read_text(encoding="utf-8")
        assert "http://suite:4723" in generated
        assert "def test_smoke" in generated

    def test_execute_live_and_generate_match_full_path_config_ordering(self, tmp_path, internal_log):
        from optics_framework.helper import generate as generate_module
        from optics_framework.helper import live as live_module

        cfg = (
            "driver_sources:\n  - appium:\n      enabled: false\n      url: {url}\n"
            "elements_sources:\n  - appium_find_element:\n      enabled: false\n"
        )
        (tmp_path / "test_cases.csv").write_text("test_case,test_step\nTC,Mod\n")
        (tmp_path / "modules.csv").write_text("module_name,module_step\nMod,Sleep,0\n")
        (tmp_path / "elements.csv").write_text("element_name,element_id\nbtn,own\n")
        (tmp_path / "a").mkdir()
        (tmp_path / "a" / "config.yaml").write_text(cfg.format(url="http://nested:4723"))
        (tmp_path / "config.yaml").write_text(cfg.format(url="http://root:4723"))

        *_, exec_cfg = execute_module.find_files(str(tmp_path))
        assert exec_cfg.driver_sources[0]["appium"].url == "http://root:4723"

        controller = live_module.LiveController(str(tmp_path))
        try:
            assert controller.config.driver_sources[0]["appium"].url == "http://root:4723"
        finally:
            controller.teardown()

        generate_module.generate_test_file(str(tmp_path), framework="pytest")
        generated = (tmp_path / "generated" / "Tests" / f"test_{tmp_path.name}.py").read_text(encoding="utf-8")
        assert "http://root:4723" in generated
        assert "http://nested:4723" not in generated

    def test_named_partial_config_and_non_mapping_yaml_do_not_displace_full_config(self, tmp_path, internal_log, monkeypatch):
        from optics_framework.helper import generate as generate_module
        from optics_framework.helper import live as live_module

        monkeypatch.delenv("UNSET_PARTIAL_ENV", raising=False)
        (tmp_path / "test_cases.csv").write_text("test_case,test_step\nTC,Mod\n")
        (tmp_path / "modules.csv").write_text("module_name,module_step\nMod,Sleep,0\n")
        (tmp_path / "elements.csv").write_text("element_name,element_id\nbtn,own\n")
        (tmp_path / "a_full.yaml").write_text(
            "driver_sources:\n  - appium:\n      enabled: false\n      url: http://full:4723\n"
            "elements_sources:\n  - appium_find_element:\n      enabled: false\n"
        )
        (tmp_path / "config.yaml").write_text("log_level: DEBUG\nproject_path: $UNSET_PARTIAL_ENV\n")
        (tmp_path / "list_data.yaml").write_text("- alpha\n- beta\n")

        controller = live_module.LiveController(str(tmp_path))
        try:
            assert controller.config.driver_sources[0]["appium"].url == "http://full:4723"
        finally:
            controller.teardown()

        generate_module.generate_test_file(str(tmp_path), framework="pytest")
        generated = (tmp_path / "generated" / "Tests" / f"test_{tmp_path.name}.py").read_text(encoding="utf-8")
        assert "http://full:4723" in generated
        assert not [t for lvl, t in internal_log if lvl == "WARNING" and "More than one config file" in t]

    def test_live_handles_malformed_named_config_and_non_utf8_nested_yaml(self, tmp_path, monkeypatch):
        from optics_framework.common.error import Code, OpticsError
        from optics_framework.helper import live as live_module

        # Partial root config stays selected if a nested named config fails with OSError
        partial_dir = tmp_path / "partial_oserror"
        partial_dir.mkdir()
        (partial_dir / "config.yaml").write_text("log_level: DEBUG\n")
        nested_dir = partial_dir / "nested"
        nested_dir.mkdir()
        (nested_dir / "config.yaml").write_text("driver_sources: []\n")
        (nested_dir / "bad.yaml").write_bytes(b"\xff\xfe: [\n")
        real_loader = live_module.load_project_yaml

        def _fake_load(path: str):
            if os.path.normpath(path) == os.path.normpath(str(nested_dir / "config.yaml")):
                raise OSError("unreadable")
            return real_loader(path)

        monkeypatch.setattr(live_module, "load_project_yaml", _fake_load)
        partial_controller = live_module.LiveController(str(partial_dir))
        try:
            assert partial_controller.config.log_level == "DEBUG"
        finally:
            partial_controller.teardown()

        # Non-UTF-8 bytes in a conventional config.yml raise OpticsError(E0501), not raw UnicodeDecodeError
        bad_utf8_dir = tmp_path / "bad_utf8_named"
        bad_utf8_dir.mkdir()
        (bad_utf8_dir / "config.yml").write_bytes(b"\xff\xfe: [\n")
        bad_utf8_folder = str(bad_utf8_dir)
        with pytest.raises(OpticsError) as utf8_caught:
            live_module.LiveController(bad_utf8_folder)
        assert utf8_caught.value.code == Code.E0501

        # Malformed root config.yaml in an isolated folder raises OpticsError(E0501) even when another full YAML exists
        malformed_root = tmp_path / "malformed_root"
        malformed_root.mkdir()
        full_cfg = (
            "driver_sources:\n  - appium:\n      enabled: false\n      url: http://valid:4723\n"
            "elements_sources:\n  - appium_find_element:\n      enabled: false\n"
        )
        (malformed_root / "a_full.yaml").write_text(full_cfg)
        (malformed_root / "config.yaml").write_text("driver_sources: [\n")
        malformed_folder = str(malformed_root)
        with pytest.raises(OpticsError) as caught:
            live_module.LiveController(malformed_folder)
        assert caught.value.code == Code.E0501
        assert "config.yaml" in caught.value.message

    @pytest.mark.parametrize(
        "cfg_yaml, expected, excluded",
        [
            (
                "driver_sources:\n  - appium:\n      enabled: false\n      url: http://alias:4723\n"
                "element_sources:\n  - appium_find_element:\n      enabled: false\n      url: $FINDER_URL\n",
                ["appium_find_element", "$FINDER_URL"],
                ["element_sources"],
            ),
            (
                "driver_sources:\n  - appium:\n      enabled: false\n      url: http://both:4723\n"
                "elements_sources:\n  - playwright_find_element:\n      enabled: false\n"
                "element_sources:\n  - appium_find_element:\n      enabled: false\n",
                ["playwright_find_element", "elements_sources"],
                ["appium_find_element", "element_sources"],
            ),
        ],
        ids=["element_sources-alias", "elements_sources-precedence"],
    )
    def test_generate_normalizes_element_sources_preserving_elements_sources_precedence(
        self, tmp_path, cfg_yaml, expected, excluded
    ):
        from optics_framework.helper import generate as generate_module

        (tmp_path / "test_cases.csv").write_text("test_case,test_step\nTC,Mod\n")
        (tmp_path / "modules.csv").write_text("module_name,module_step\nMod,Sleep,0\n")
        (tmp_path / "elements.csv").write_text("element_name,element_id\nbtn,own\n")
        (tmp_path / "z_settings.yaml").write_text(cfg_yaml)

        generate_module.generate_test_file(str(tmp_path), framework="pytest")
        generated = (tmp_path / "generated" / "Tests" / f"test_{tmp_path.name}.py").read_text(encoding="utf-8")
        for token in expected:
            assert token in generated
        for token in excluded:
            assert token not in generated

    def test_nested_vs_top_level_config_ordering_matches_posix_slash_rules(self, tmp_path):
        from optics_framework.helper import execute as execute_module
        from optics_framework.helper import generate as generate_module
        from optics_framework.helper import live as live_module

        (tmp_path / "test_cases.csv").write_text("test_case,test_step\nTC,Mod\n")
        (tmp_path / "modules.csv").write_text("module_name,module_step\nMod,Sleep,0\n")
        (tmp_path / "elements.csv").write_text("element_name,element_id\nbtn,own\n")

        nested_dir = tmp_path / "a"
        nested_dir.mkdir()
        (nested_dir / "config.yaml").write_text(
            "driver_sources:\n  - appium:\n      enabled: false\n      url: http://nested:4723\n"
            "elements_sources:\n  - appium_find_element:\n      enabled: false\n"
        )
        (tmp_path / "a0.yaml").write_text(
            "driver_sources:\n  - appium:\n      enabled: false\n      url: http://top-zero:4723\n"
            "elements_sources:\n  - appium_find_element:\n      enabled: false\n"
        )

        # 'a/config.yaml' < 'a0.yaml' ('/' ASCII 47 < '0' ASCII 48) even on Windows where '\\' > '0'
        *_, exec_config = execute_module.find_files(str(tmp_path))
        assert exec_config.driver_sources[0]["appium"].url == "http://top-zero:4723"

        ctrl = live_module.LiveController(str(tmp_path))
        try:
            assert ctrl.config.driver_sources[0]["appium"].url == "http://top-zero:4723"
        finally:
            ctrl.teardown()

        generate_module.generate_test_file(str(tmp_path), framework="pytest")
        generated = (tmp_path / "generated" / "Tests" / f"test_{tmp_path.name}.py").read_text(encoding="utf-8")
        assert "http://top-zero:4723" in generated
        assert "http://nested:4723" not in generated
