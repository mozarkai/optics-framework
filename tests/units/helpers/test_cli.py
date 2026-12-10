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


@pytest.mark.parametrize(("argv", "expected"), [
    (["doctor"], {"folder": None, "check": False, "as_json": False}),
    (["doctor", "demo", "--check", "--json"], {"folder": "demo", "check": True, "as_json": True}),
])
def test_doctor_hands_its_flags_to_run_doctor(argv, expected):
    with patch("optics_framework.helper.doctor.run_doctor", return_value=0) as run_doctor:
        with pytest.raises(SystemExit) as stop:
            _run(argv)

    assert stop.value.code == 0
    run_doctor.assert_called_once_with(**expected)
