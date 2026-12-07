from __future__ import annotations

import subprocess  # nosec B404
import sys
from unittest.mock import patch

import pytest

from optics_framework.helper import cli
from optics_framework.helper.version import VERSION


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


@pytest.mark.parametrize(
    ("args", "expected_text"),
    [
        (["--version"], f"Optics Framework {VERSION}"),
        (["--help"], "usage: optics"),
        (["execute", "--help"], "usage: optics execute"),
        (["dry_run", "--help"], "usage: optics dry_run"),
        (["init", "--help"], "--template"),
    ],
)
def test_cli_introspection_does_not_load_runtime_dependencies(args, expected_text):
    script = """
import sys

# Simulate a missing vision dependency in a fresh process. CLI introspection
# should remain useful even when a command's runtime cannot start.
sys.modules["cv2"] = None
from optics_framework.helper.cli import main

sys.argv[0] = "optics"
try:
    main()
except SystemExit as stop:
    assert stop.code == 0
else:
    raise AssertionError("introspection did not exit")
assert "optics_framework.helper.initialize" not in sys.modules
assert "optics_framework.helper.execute" not in sys.modules
assert "numpy" not in sys.modules
assert "scipy" not in sys.modules
assert "pandas" not in sys.modules
assert "pytest" not in sys.modules
"""
    ran = subprocess.run(  # nosec B603
        [sys.executable, "-c", script, *args], capture_output=True, text=True, timeout=30, check=False,
    )
    assert ran.returncode == 0, ran.stderr
    assert expected_text in ran.stdout
    if args == ["init", "--help"]:
        assert "mobile_web" in ran.stdout
