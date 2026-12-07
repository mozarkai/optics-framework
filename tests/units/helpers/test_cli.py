from __future__ import annotations

import io
import subprocess  # nosec B404
import sys
from unittest.mock import patch

import pytest

from optics_framework.helper import cli, setup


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


class _Cp1252Stream(io.StringIO):
    @property
    def encoding(self) -> str:
        return "cp1252"

    def write(self, text: str) -> int:
        text.encode("cp1252")
        return super().write(text)


class TestSetupInstallEncoding:
    def test_setup_install_failure_writes_safely_and_keeps_extras_brackets(self, monkeypatch):
        stream = _Cp1252Stream()
        monkeypatch.setattr(cli.sys, "stdout", stream)
        failure = (
            "Installation failed: Command '['pip', 'install', 'optics-framework[appium]']' "
            "returned non-zero exit status 1.\nDownloading ━━━ 🚀 東京 café"
        )
        monkeypatch.setattr(setup, "install_extras", lambda _engines: (False, failure))
        with pytest.raises(SystemExit) as exc:
            _run(["setup", "--install", "appium"])
        assert exc.value.code == 1
        out = stream.getvalue()
        assert "optics-framework[appium]" in out
        assert "Downloading ??? ? ?? café" in out
