from __future__ import annotations

import asyncio
import json
import signal
from xml.etree import ElementTree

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

    def test_a_section_under_two_keys_is_read_whole(self, tmp_path):
        _make_project(tmp_path, _ALL_DISABLED_CONFIG)
        (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\n")
        (tmp_path / "modules" / "modules.csv").write_text("module_name,module_step\n")
        sections = {
            "Test Cases": {"First": ["Passes"]},
            "test_cases": {"Second": ["Passes"]},
            "Modules": {"Passes": ['Evaluate ${total} "1 + 1"']},
        }
        (tmp_path / "suite.yaml").write_text(yaml.safe_dump(sections, sort_keys=False))

        assert execute_module.run_project(str(tmp_path), use_printer=False) is True
        report = (tmp_path / "execution_output" / "junit_output.xml").read_text()
        for name in ("First", "Second"):
            assert report.count(f'<testcase name="{name}"') == 1


class TestANameWrittenTwiceInOneYamlFile:

    @pytest.mark.parametrize("text, kind, name", [
        ("Test Cases:\n  - Login:\n      - Passes\n  - Login:\n      - Fails\n", "test case", "Login"),
        ("Test Cases:\n  Login:\n    - Passes\ntest_cases:\n  Login:\n    - Fails\n", "test case", "Login"),
        ("Modules:\n  - Passes:\n      - Evaluate ${total} 1\n  - Passes:\n      - Evaluate ${total} 2\n", "module", "Passes"),
        ("Elements:\n  - start: '1'\n  - start: '2'\n", "element", "start"),
    ], ids=["test case listed twice", "test case under two section keys", "module listed twice", "element listed twice"])
    @pytest.mark.parametrize("entry", [execute_module.run_project, execute_module.dryrun_main], ids=["execute", "dry_run"])
    def test_stops_the_run_naming_it_and_the_file(self, tmp_path, monkeypatch, capsys, entry, text, kind, name):
        monkeypatch.setenv("COLUMNS", "400")
        _make_project(tmp_path, _ALL_DISABLED_CONFIG)
        (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nTC One,Passes\n")
        (tmp_path / "modules" / "modules.csv").write_text("module_name,module_step,param_1,param_2\nPasses,Evaluate,total,1\nFails,Evaluate,total,1 +\n")
        (tmp_path / "suite.yaml").write_text(text)
        folder = str(tmp_path)
        with pytest.raises(SystemExit) as stopped:
            entry(folder, use_printer=False)
        shown = capsys.readouterr().err
        assert stopped.value.code == 1
        assert "Cannot start: E0501" in shown
        assert f"{tmp_path / 'suite.yaml'}: {kind} '{name}' is written twice" in shown
        assert "Rename one, or merge them into one entry." in shown


class TestYamlModuleStepIsText:
    """A YAML module step YAML does not read as text stops the run, so no written step is skipped."""

    _FIRST = "    - Evaluate ${total} 1\n"

    @staticmethod
    def _project(tmp_path, body: str):
        _make_project(tmp_path, _ALL_DISABLED_CONFIG)
        (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nCheckout,Check Total\n")
        (tmp_path / "modules" / "modules.csv").write_text("module_name,module_step\n")
        (tmp_path / "suite.yaml").write_text(f"Modules:\n  Check Total:\n{body}")

    @pytest.mark.parametrize("body, refused", [
        (_FIRST + "    - Evaluate ${label} \"'Total: 5' == ${total}\"\n", "has the step {'Evaluate ${label}"),
        (_FIRST + "    - [Sleep, 1]\n", "which YAML reads as a list"),
        (_FIRST + "    - \"${keyword} 1\"\n", "names no keyword or module"),
        ("    Evaluate ${label} Total: 5\n", "is written as {'Evaluate ${label} Total': 5}"),
    ], ids=["colon space", "flow list", "no keyword", "one string with colon space"])
    def test_a_step_that_is_not_one_step_of_text_stops_the_run(self, tmp_path, capsys, monkeypatch, body, refused):
        monkeypatch.setenv("COLUMNS", "300")
        self._project(tmp_path, body)
        project = str(tmp_path)

        with pytest.raises(SystemExit) as stopped:
            execute_module.run_project(project, use_printer=False)

        assert stopped.value.code == 1
        err = capsys.readouterr().err
        assert "Cannot start: E0503" in err
        assert "module 'Check Total'" in err
        assert refused in err
        assert not (tmp_path / "execution_output" / "junit_output.xml").exists()

    @pytest.mark.parametrize("body, runs", [
        (_FIRST + "    - \"Evaluate ${label} \\\"'Total: 5' == 'Total: 5'\\\"\"\n", 2),
        ("    \"Evaluate ${label} \\\"'Total: 5' == 'Total: 5'\\\"\"\n", 1),
    ], ids=["list", "one string"])
    def test_the_step_in_quotes_runs(self, tmp_path, body, runs):
        self._project(tmp_path, body)

        assert execute_module.run_project(str(tmp_path), use_printer=False) is True
        report = (tmp_path / "execution_output" / "junit_output.xml").read_text()
        assert report.count('<kw name="Evaluate" status="PASS"') == runs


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
        ({"permissions": {"telepathy": "allow"}}, None, ["Unknown permission 'telepathy'"]),
        ({}, [_SWIPE], ["popup_rules.json", "popup_rules['Rate Us'].action.type", "'swipe'"]),
        ({}, "[" + json.dumps(_RULE)[:-1] + ', "action": {"type": "back"}}]',
         ["popup_rules.json: 'action' is written twice in one object"]),
    ], ids=["unknown action", "permission name", "rules file", "rules file key twice"])
    def test_the_error_names_the_bad_field_and_value(self, tmp_path, monkeypatch, capsys, config, rules_file, expected):
        monkeypatch.setenv("COLUMNS", "400")
        _make_project(tmp_path, _APPIUM_CONFIG + (yaml.safe_dump(config) if config else ""))
        if rules_file is not None:
            (tmp_path / "popup_rules.json").write_text(rules_file if isinstance(rules_file, str) else json.dumps(rules_file))
        folder = str(tmp_path)
        with pytest.raises(SystemExit) as stopped:
            execute_module.run_project(folder, use_printer=False)
        shown = capsys.readouterr().err
        assert stopped.value.code == 1
        assert "Cannot start: E0501" in shown
        for text in expected:
            assert text in shown


class TestAKeyWrittenTwiceInAProjectYamlFile:

    @pytest.mark.parametrize("file_name, text, said", [
        ("suite.yaml", "Modules:\n  Add One:\n    - Evaluate ${total} 1\n  Add One:\n    - Evaluate ${total} 2\n",
         "'Add One' is written on line 2 and again on line 4"),
        ("suite.yaml", "Elements:\n  start: '1'\n  start: '2'\n", "'start' is written on line 2 and again on line 3"),
        ("suite.yaml", "Test Cases:\n  TC One:\n    - Launch App\n  TC One:\n    - Launch App\n",
         "'TC One' is written on line 2 and again on line 4"),
        ("config.yaml", _ALL_DISABLED_CONFIG + "driver_sources:\n  - appium: {enabled: false}\n",
         "'driver_sources' is written on line 1 and again on line 9"),
        ("suite.yaml", "Elements:\n  <<: {start: '1', start: '2'}\n",
         "'start' is written on line 2, column 8 and again on line 2, column 20"),
        ("suite.yaml", "Elements: {start: '1', start: '2'}\n",
         "'start' is written on line 1, column 12 and again on line 1, column 24"),
        ("suite.yaml", "Elements:\n  &key start: '1'\n  *key : '2'\n", "'start' is written on line 2 and again on line 3"),
        ("suite.yaml", "Elements:\n  on: '1'\n  true: '2'\n", "'on' on line 2 and 'true' on line 3 are the same key"),
    ], ids=["module", "element", "test case", "config key", "merge source", "flow mapping", "alias key", "two spellings"])
    @pytest.mark.parametrize("entry", [execute_module.run_project, execute_module.dryrun_main], ids=["execute", "dry_run"])
    def test_stops_the_run_naming_the_key_and_where_it_is_written(self, tmp_path, monkeypatch, capsys, entry, file_name, text, said):
        monkeypatch.setenv("COLUMNS", "400")
        _make_project(tmp_path, _ALL_DISABLED_CONFIG)
        (tmp_path / file_name).write_text(text)
        folder = str(tmp_path)
        with pytest.raises(SystemExit) as stopped:
            entry(folder, use_printer=False)
        shown = capsys.readouterr().err
        assert stopped.value.code == 1
        assert "Cannot start: E0501" in shown
        assert f"{tmp_path / file_name}: {said}; only the last would be read" in shown

    @pytest.mark.parametrize("elements", [
        "  <<: {start: '1', other: '5'}\n  start: '2'\n",
        "  <<: &base\n    <<: {start: '1'}\n    start: '2'\n  copied: *base\n",
        "  =: 'equals'\n  start: '2'\n",
    ], ids=["override of a merged key", "merge source reused by an alias", "plain = key"])
    def test_a_mapping_that_writes_each_key_once_still_runs(self, tmp_path, elements):
        _make_project(tmp_path, _ALL_DISABLED_CONFIG)
        (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nTC One,Add One\n")
        (tmp_path / "modules" / "modules.csv").write_text("module_name,module_step\n")
        (tmp_path / "suite.yaml").write_text(
            "Modules:\n"
            "  Add One:\n    - Evaluate ${total} \"${start} + 1\"\n    - Condition \"${total} != 3\" Broken\n"
            "  Broken:\n    - Evaluate ${never} \"1 / 0\"\n"
            "Elements:\n" + elements
        )
        assert execute_module.run_project(str(tmp_path), use_printer=False) is True


_LOGGED_CONFIG = """\
driver_sources: []
elements_sources: []
file_log: true
json_log: true
"""


def _driverless_project(folder, config_text=_LOGGED_CONFIG):
    folder.mkdir()
    (folder / "config.yaml").write_text(config_text)
    (folder / "modules.csv").write_text("module_name,module_step,param_1,param_2\nM,Evaluate,${x},1+1\n")
    (folder / "test_cases.csv").write_text("test_case,test_step\nT,M\n")


class TestARunNeverWritesThroughASymlinkTheProjectBrings:

    @pytest.mark.parametrize("planted", [
        "junit_output.xml", "logs.json", "execution_logs.log", "screens/page_sources_log.xml", "downloads/report.pdf", ".",
    ], ids=["junit report", "json events", "log", "nested capture", "dangling download", "the output folder"])
    @pytest.mark.parametrize("entry", [execute_module.run_project, execute_module.dryrun_main], ids=["execute", "dry_run"])
    def test_the_run_stops_before_it_writes_and_the_linked_file_is_untouched(self, tmp_path, capsys, entry, planted):
        project, elsewhere = tmp_path / "project", tmp_path / "elsewhere"
        _driverless_project(project)
        elsewhere.mkdir()
        outside = elsewhere / "authorized_keys"
        outside.write_text("ssh-ed25519 AAAA user@host\n")
        link = project / "execution_output" / planted
        if planted != ".":
            link.parent.mkdir(parents=True, exist_ok=True)
        try:
            if planted == ".":
                (project / "execution_output").symlink_to(elsewhere, target_is_directory=True)
            elif planted.startswith("downloads/"):
                link.symlink_to(elsewhere / "agent.plist")
            else:
                link.symlink_to(outside)
        except OSError:
            pytest.skip("symlinks are not permitted in this environment")

        folder = str(project)
        with pytest.raises(SystemExit) as stopped:
            entry(folder, use_printer=False)

        assert stopped.value.code == 1
        assert "Cannot start: E0501" in capsys.readouterr().err
        assert sorted(path.name for path in elsewhere.iterdir()) == ["authorized_keys"]
        assert outside.read_text() == "ssh-ed25519 AAAA user@host\n"

    @pytest.mark.parametrize("entry", [execute_module.run_project, execute_module.dryrun_main], ids=["execute", "dry_run"])
    def test_a_dot_dot_out_of_a_linked_folder_is_refused(self, tmp_path, capsys, entry):
        project, elsewhere = tmp_path / "project", tmp_path / "elsewhere"
        elsewhere.mkdir()
        raw = f"{(project / 'link').as_posix()}/../execution_output"
        _driverless_project(project, _LOGGED_CONFIG + f"execution_output_path: {raw}\n")
        try:
            (project / "link").symlink_to(elsewhere / "inner", target_is_directory=True)
        except OSError:
            pytest.skip("symlinks are not permitted in this environment")
        (elsewhere / "inner").mkdir()

        folder = str(project)
        with pytest.raises(SystemExit) as stopped:
            entry(folder, use_printer=False)

        assert stopped.value.code == 1
        assert "Cannot start: E0501" in capsys.readouterr().err
        assert sorted(path.name for path in elsewhere.iterdir()) == ["inner"]
        assert not (project / "execution_output").exists()

    @pytest.mark.parametrize("entry", [execute_module.run_project, execute_module.dryrun_main], ids=["execute", "dry_run"])
    def test_a_linked_output_folder_named_in_config_gets_no_log_file(self, tmp_path, capsys, entry):
        project, elsewhere = tmp_path / "project", tmp_path / "elsewhere"
        elsewhere.mkdir()
        _driverless_project(project, _LOGGED_CONFIG + "execution_output_path: ./out\n")
        try:
            (project / "out").symlink_to(elsewhere, target_is_directory=True)
        except OSError:
            pytest.skip("symlinks are not permitted in this environment")

        folder = str(project)
        with pytest.raises(SystemExit) as stopped:
            entry(folder, use_printer=False)

        assert stopped.value.code == 1
        assert "Cannot start: E0501" in capsys.readouterr().err
        assert not list(elsewhere.iterdir())

    def test_an_output_folder_outside_the_project_is_the_users_choice(self, tmp_path):
        project, shared = tmp_path / "project", tmp_path / "shared"
        _driverless_project(project, _LOGGED_CONFIG + f"execution_output_path: {shared.as_posix()}\n")

        assert execute_module.run_project(str(project), use_printer=False) is True
        assert (shared / "junit_output.xml").is_file()


class TestARunKeepsItsLogAndJsonFilesInTheProject:

    @pytest.mark.parametrize("line", [
        "log_path: ~/.ssh/authorized_keys", "log_path: {elsewhere}/authorized_keys", "log_path: ../authorized_keys",
        "json_path: ~/.ssh/authorized_keys", "json_path: {elsewhere}/authorized_keys", "json_path: ../authorized_keys",
    ], ids=["log in home", "log absolute", "log up a folder", "json in home", "json absolute", "json up a folder"])
    @pytest.mark.parametrize("entry", [execute_module.run_project, execute_module.dryrun_main], ids=["execute", "dry_run"])
    def test_a_path_outside_the_project_stops_the_run_before_it_writes(self, tmp_path, monkeypatch, capsys, entry, line):
        project, elsewhere, home = tmp_path / "project", tmp_path / "elsewhere", tmp_path / "home"
        (home / ".ssh").mkdir(parents=True)
        elsewhere.mkdir()
        monkeypatch.setenv("HOME", str(home))
        line = line.format(elsewhere=elsewhere.as_posix())
        _driverless_project(project, _LOGGED_CONFIG + line + "\n")

        folder = str(project)
        with pytest.raises(SystemExit) as stopped:
            entry(folder, use_printer=False)

        err = capsys.readouterr().err
        assert stopped.value.code == 1
        assert "Cannot start: E0501" in err
        assert line.split(":")[0] in err
        assert not list(elsewhere.iterdir())
        assert not list((home / ".ssh").iterdir())
        assert not (tmp_path / "authorized_keys").exists()
        assert not (project / "execution_output").exists()

    @pytest.mark.parametrize("entry", [execute_module.run_project, execute_module.dryrun_main], ids=["execute", "dry_run"])
    def test_a_path_inside_the_project_is_written(self, tmp_path, monkeypatch, entry):
        project = tmp_path / "project"
        _driverless_project(project, _LOGGED_CONFIG + "log_path: ./logs/run.log\njson_path: reports/events.json\n")
        (project / "logs").mkdir()
        monkeypatch.chdir(project)

        entry(str(project), use_printer=False)

        assert (project / "logs" / "run.log").stat().st_size > 0
        assert json.loads((project / "reports" / "events.json").read_text())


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


class TestATestCaseNameInTwoFiles:

    @pytest.mark.parametrize("second_file, second_text", [
        ("b_regression.csv", "test_case,test_step\nLogin,Check B\n"),
        ("b_regression.yaml", "Test Cases:\n  - Login:\n      - Check B\n"),
    ], ids=["csv and csv", "csv and yaml"])
    @pytest.mark.parametrize("entry", [execute_module.run_project, execute_module.dryrun_main], ids=["execute", "dry_run"])
    def test_stops_the_run_naming_both_files(self, tmp_path, monkeypatch, capsys, entry, second_file, second_text):
        monkeypatch.setenv("COLUMNS", "400")
        _make_project(tmp_path, _ALL_DISABLED_CONFIG)
        (tmp_path / "test_cases" / "test_cases.csv").unlink()
        (tmp_path / "test_cases" / "a_smoke.csv").write_text("test_case,test_step\nLogin,Check A\n")
        (tmp_path / "test_cases" / second_file).write_text(second_text)
        (tmp_path / "modules" / "modules.csv").write_text(
            "module_name,module_step,param_1,param_2\nCheck A,Evaluate,which,1\nCheck B,Evaluate,which,2\n"
        )
        folder = str(tmp_path)
        with pytest.raises(SystemExit) as stopped:
            entry(folder, use_printer=False)
        shown = capsys.readouterr().err
        assert stopped.value.code == 1
        assert "Cannot start: E0503" in shown
        assert f"Test case 'Login' is defined in test_cases/a_smoke.csv and test_cases/{second_file}." in shown

    def test_rows_of_one_file_with_the_same_name_still_run(self, tmp_path):
        _make_project(tmp_path, _ALL_DISABLED_CONFIG)
        (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nLogin,Check A\nLogin,Check B\n")
        (tmp_path / "modules" / "modules.csv").write_text(
            "module_name,module_step,param_1,param_2\nCheck A,Evaluate,which,1\nCheck B,Evaluate,which,2\n"
        )
        assert execute_module.run_project(str(tmp_path), use_printer=False) is True
        report = ElementTree.parse(tmp_path / "execution_output" / "junit_output.xml").getroot()
        assert [module.get("name") for module in report.find(".//testcase").findall("kw")] == ["Check A", "Check B"]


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
    @pytest.mark.parametrize("skipped", [".venv", "venv"])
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
