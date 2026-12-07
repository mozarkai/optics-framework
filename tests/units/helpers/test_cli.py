from __future__ import annotations

import subprocess  # nosec B404
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from optics_framework.helper import cli


def _run(argv):
    """Run cli.main() against a fake argv."""
    with patch.object(cli.sys, "argv", ["optics", *argv]):
        cli.main()


class TestStartupImportGuard:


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


class _TerminalLikeStdin:
    """A stdin that reports a terminal, as the Windows NUL device does, with no answer to give."""

    def __init__(self, *lines):
        self._lines = list(lines)

    def isatty(self):
        return True

    def readable(self):
        return True

    def readline(self):
        return self._lines.pop(0) if self._lines else ""


class TestInitNamePrompt:
    """``optics init`` with no name must ask for the positional, not raise EOFError."""

    def _args(self):
        return SimpleNamespace(
            name_positional=None, name_flag=None, path=None, force=False, template=None, git_init=False,
        )

    def test_end_of_input_names_the_positional_that_is_missing(self, monkeypatch):
        monkeypatch.setattr(cli.sys, "stdin", _TerminalLikeStdin())
        command, args = cli.InitCommand(), self._args()

        with pytest.raises(ValueError, match="pass it as a positional"):
            command.execute(args)

    def test_a_blank_answer_asks_for_a_name(self, monkeypatch):
        monkeypatch.setattr(cli.sys, "stdin", _TerminalLikeStdin("\n"))
        command, args = cli.InitCommand(), self._args()

        with pytest.raises(ValueError, match="A project name is required"):
            command.execute(args)

    def test_the_typed_name_creates_the_project(self, monkeypatch, tmp_path):
        monkeypatch.setattr(cli.sys, "stdin", _TerminalLikeStdin("demo\n"))
        made = []
        monkeypatch.setattr(
            "optics_framework.helper.initialize.create_project", lambda args: made.append(args.name),
        )
        args = self._args()
        args.path = str(tmp_path)

        cli.InitCommand().execute(args)

        assert made == ["demo"]
