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


@pytest.mark.parametrize(("argv", "printed", "not_loaded"), [
    pytest.param(["--help"], "usage: optics",
                 ["optics_framework.helper.execute", "pandas", "pytest", "cv2", "requests"], id="help"),
    pytest.param(["list"], "Press Element",
                 ["optics_framework.common.expose_api", "fastapi", "pandas", "pytest"], id="list"),
])
def test_a_command_loads_only_what_it_uses(argv, printed, not_loaded):
    script = f'''
import sys
from optics_framework.helper.cli import main

sys.argv = ["optics", *{argv!r}]
try:
    main()
except SystemExit as stop:
    assert stop.code in (0, None), stop.code
loaded = [name for name in {not_loaded!r} if name in sys.modules]
assert not loaded, loaded
'''
    ran = subprocess.run(  # nosec B603
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=60, check=False,
    )
    assert ran.returncode == 0, ran.stderr
    assert printed in ran.stdout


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
