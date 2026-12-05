from __future__ import annotations

import os
import subprocess  # nosec B404
import sys
from importlib.util import find_spec
from unittest.mock import patch

import pytest

from optics_framework.common.runner.event_stream import OutputMode
from optics_framework.helper import abort, cli, doctor, execute
from optics_framework.helper.environment import EnvKind, Environment


def _run(argv):
    """Run cli.main() against a fake argv."""
    with patch.object(cli.sys, "argv", ["optics", *argv]):
        cli.main()


class TestExitCodeMapping:


    def test_unexpected_error_maps_to_1(self):
        with patch.object(doctor, "run_doctor", side_effect=RuntimeError("boom")):
            with pytest.raises(SystemExit) as exc:
                _run(["doctor"])
        assert exc.value.code == 1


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


    def test_missing_command_dependency_keeps_reinstall_guidance(self, capsys):
        with patch.dict(cli.sys.modules, {"optics_framework.helper.setup": None}):
            with pytest.raises(SystemExit) as exc:
                _run(["setup", "--list"])
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "This Optics command could not load" in err
        assert "optics_framework.helper.setup" in err
        assert "Reinstall the package" in err


def test_help_works_without_loading_runner_dependencies():
    script = '''
import sys
from optics_framework.helper.cli import main

sys.argv = ["optics", "--help"]
try:
    main()
except SystemExit as stop:
    assert stop.code == 0
else:
    raise AssertionError("help did not exit")
assert "optics_framework.helper.execute" not in sys.modules
assert "pandas" not in sys.modules
assert "pytest" not in sys.modules
'''
    ran = subprocess.run(  # nosec B603
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=30, check=False,
    )
    assert ran.returncode == 0, ran.stderr
    assert "usage: optics" in ran.stdout


class TestServerOnlyVariables:
    @pytest.mark.parametrize(("args", "refused"), [
        (["--version"], False),
        (["list"], False),
        (["serve", "--port", "0"], True),
        pytest.param(["mcp", "--transport", "http", "--port", "0"], True,
                     marks=pytest.mark.skipif(find_spec("fastmcp") is None, reason="needs the mcp extra")),
    ], ids=["version", "list", "serve", "mcp over http"])
    def test_a_malformed_token_list_stops_only_the_servers(self, args, refused):
        # No inherited OPTICS_ variable, so the shell's own guard settings cannot raise another error.
        env = {name: value for name, value in os.environ.items() if not name.startswith("OPTICS_")}
        env |= {"OPTICS_API_TOKENS": "alice", "OPTICS_NO_UPDATE_CHECK": "1"}
        # A new process, because the CLI read the variable while importing its commands.
        result = subprocess.run(  # nosec B603
            [sys.executable, "-m", "optics_framework.helper.cli", *args],
            capture_output=True, text=True, timeout=120, env=env, stdin=subprocess.DEVNULL,
        )
        assert result.returncode == (1 if refused else 0)
        assert ("E0501" in result.stderr and "OPTICS_API_TOKENS entry 1" in result.stderr) is refused
        assert "Traceback" not in result.stderr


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
        with patch.object(execute, entry) as run:
            _run([command, "myproj", *flags])
        assert run.call_args.kwargs["output"] is expected
