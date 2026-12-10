from __future__ import annotations

import subprocess  # nosec B404
import sys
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

    @pytest.mark.parametrize(
        ("answers", "message"),
        [
            pytest.param((), "A project name is required (pass it as a positional).", id="end-of-input"),
            pytest.param(("\n",), "A project name is required.", id="blank-answer"),
        ],
    )
    def test_a_missing_name_exits_with_the_validation_error(self, monkeypatch, capsys, answers, message):
        monkeypatch.setattr(cli.sys, "stdin", _TerminalLikeStdin(*answers))

        with pytest.raises(SystemExit) as stop:
            _run(["init"])

        assert stop.value.code == 3
        err = capsys.readouterr().err
        assert f"Error: {message}" in err

    def test_the_typed_name_creates_the_project(self, monkeypatch, tmp_path):
        monkeypatch.setattr(cli.sys, "stdin", _TerminalLikeStdin("demo\n"))

        _run(["init", "--path", str(tmp_path)])

        created = tmp_path / "demo"
        assert (created / "config.yaml").is_file()
        assert (created / "test_cases" / "test_cases.csv").is_file()
