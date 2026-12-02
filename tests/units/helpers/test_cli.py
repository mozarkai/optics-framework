from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.runner.event_stream import OutputMode
from optics_framework.helper import abort, cli
from optics_framework.helper.environment import EnvKind, Environment


def _run(argv):
    """Run cli.main() against a fake argv."""
    with patch.object(cli.sys, "argv", ["optics", *argv]):
        cli.main()


class TestExitCodeMapping:


    def test_unexpected_error_maps_to_1(self):
        with patch.object(cli, "run_doctor", side_effect=RuntimeError("boom")):
            with pytest.raises(SystemExit) as exc:
                _run(["doctor"])
        assert exc.value.code == 1

    def test_optics_error_uses_cannot_start_panel(self, monkeypatch, capsys):
        # A project mistake must not fall through to "Unexpected error" / optics doctor.
        monkeypatch.setenv("COLUMNS", "400")
        error = OpticsError(
            Code.E0501,
            message="proj/popup_rules.json: popup_rules['Rate Us'].detect: Field required",
        )
        with patch.object(cli, "generate_framework_code", side_effect=error):
            with pytest.raises(SystemExit) as stopped:
                _run(["generate", "proj"])
        err = capsys.readouterr().err
        assert stopped.value.code == 1
        assert "Cannot start: E0501" in err
        assert "popup_rules['Rate Us'].detect: Field required" in err
        assert "Unexpected error" not in err
        assert "optics doctor" not in err


class TestGenerateOpticsError:

    def test_bad_popup_rules_json_raises_optics_error(self, tmp_path):
        # Pins the generate path that used to reach cli._run as an "Unexpected error".
        from optics_framework.helper.generate import generate_test_file

        (tmp_path / "config.yaml").write_text(
            "driver_sources:\n  - appium:\n      enabled: true\n"
            "      url: http://127.0.0.1:1\n"
            "elements_sources:\n  - appium_find_element:\n      enabled: true\n",
            encoding="utf-8",
        )
        (tmp_path / "test_cases.csv").write_text(
            "test_case,test_step\nLogin Test,Login Module\n", encoding="utf-8"
        )
        (tmp_path / "modules.csv").write_text(
            "module_name,module_step,param_1\nLogin Module,Launch App,\n",
            encoding="utf-8",
        )
        (tmp_path / "elements.csv").write_text(
            "Element_Name,Element_ID\nbtn,id:btn\n", encoding="utf-8"
        )
        (tmp_path / "popup_rules.json").write_text(
            json.dumps(
                [
                    {
                        "name": "Rate Us",
                        "action": {"type": "tap", "target": "Maybe Later"},
                    }
                ]
            ),
            encoding="utf-8",
        )
        folder = str(tmp_path)
        with pytest.raises(OpticsError) as caught:
            generate_test_file(folder, "pytest", None)
        assert caught.value.code == Code.E0501
        assert "popup_rules['Rate Us'].detect: Field required" in caught.value.message
        assert "function-after" not in caught.value.message


class TestSetupInstallErrors:
    def test_invalid_engine_token_exits_nonzero(self, capsys):
        with pytest.raises(SystemExit) as exc:
            _run(["setup", "--install", "banana"])
        assert exc.value.code == 1
        out = capsys.readouterr().out
        assert "Invalid engine(s): banana" in out
        assert "optics setup --list" in out

    def test_malformed_version_specifier_exits_nonzero(self, capsys):
        with pytest.raises(SystemExit) as exc:
            _run(["setup", "--install", "appium=4.2"])
        assert exc.value.code == 1
        assert "invalid version" in capsys.readouterr().out


def _env(kind, *, manager=None, has_pip=True):
    return Environment(kind=kind, python="/py", prefix="/prefix",
                       has_pip=has_pip, writable=True, manager=manager,
                       uv="/usr/bin/uv")


class TestReinstallGuidance:
    @pytest.mark.parametrize("env, expected", [
        (_env(EnvKind.VENV), "pip install --force-reinstall"),
        (_env(EnvKind.VENV, has_pip=False), "uv pip install"),
        (_env(EnvKind.TOOL, manager="pipx", has_pip=False), "pipx reinstall"),
        (_env(EnvKind.TOOL, manager="uv", has_pip=False), "uv tool install --reinstall"),
        (_env(EnvKind.PROJECT, manager="poetry"), "poetry add"),
    ])
    def test_command_matches_the_environment(self, monkeypatch, env, expected):
        monkeypatch.setattr(abort, "detect", lambda: env)
        assert abort.reinstall_guidance()[-1].strip().startswith(expected)


class TestStartupImportGuard:
    def test_failure_shows_the_real_error_and_how_to_recover(self, capsys):
        error = ImportError("No module named 'pydantic'")
        with pytest.raises(SystemExit) as exc:
            cli._abort_on_import_error(error)
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "pydantic" in err
        assert "Reinstall the package" in err
        assert "optics-framework" in err


class TestCommandForwarding:

    @pytest.mark.parametrize(
        ("flags", "expected"),
        [
            ([], OutputMode.AUTO),
            (["--output", "plain"], OutputMode.PLAIN),
            (["--output", "jsonl"], OutputMode.JSONL),
            (["--use-printer"], OutputMode.TREE),
            (["--no-use-printer"], OutputMode.NONE),
        ],
    )
    @pytest.mark.parametrize(("command", "entry"), [("execute", "execute_main"), ("dry_run", "dryrun_main")])
    def test_execute_and_dry_run_forward_the_output_mode(self, command, entry, flags, expected):
        with patch.object(cli, entry) as run:
            _run([command, "myproj", *flags])
        assert run.call_args.kwargs["output"] is expected
