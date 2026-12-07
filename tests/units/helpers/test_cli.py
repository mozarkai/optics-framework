from __future__ import annotations

import os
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


def test_a_known_error_is_reported_with_its_code_and_hint(capsys):
    from types import SimpleNamespace

    from optics_framework.common.error import Code, OpticsError

    def refuse(_args):
        raise OpticsError(Code.E0501, "OPTICS_API_TOKENS entry 1 needs a name and a token", hint="Write name:token")

    args = SimpleNamespace(func=refuse)
    with pytest.raises(SystemExit) as stop:
        cli._run(args)
    assert stop.value.code == 1
    err = capsys.readouterr().err
    assert "E0501: OPTICS_API_TOKENS entry 1 needs a name and a token" in err
    assert "Hint: Write name:token" in err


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


@pytest.mark.parametrize(("variable", "value", "also_set"), [
    ("OPTICS_API_TOKENS", "alice", None),
    ("OPTICS_API_TOKENS", "alice:one", "OPTICS_API_TOKEN"),
    ("OPTICS_CORS_ORIGINS", "*", None),
    ("OPTICS_ALLOWED_HOSTS", "*", None),
])
def test_a_bad_server_only_value_does_not_stop_another_command(variable, value, also_set):
    """These configure only the servers, so a malformed one must not break `optics --version`."""
    env = {**os.environ, variable: value}
    if also_set:
        env[also_set] = "shared"
    script = '''
import sys
from optics_framework.helper.cli import main

sys.argv = ["optics", "list"]
main()
'''
    ran = subprocess.run(  # nosec B603
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=60, check=False, env=env,
    )
    assert ran.returncode == 0, ran.stderr
    assert "Assert Presence" in ran.stdout
