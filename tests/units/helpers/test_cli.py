from __future__ import annotations

import os
import subprocess  # nosec B404
import sys
from importlib.util import find_spec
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
