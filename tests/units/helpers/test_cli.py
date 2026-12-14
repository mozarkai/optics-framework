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


def test_quickstart_puts_a_home_relative_project_in_home(tmp_path):
    home, cwd = tmp_path / "home", tmp_path / "cwd"
    home.mkdir()
    cwd.mkdir()
    # web, skip the install, take the browser sample, default name, the location,
    # keep the sample's config, no first run.
    answers = "web\nn\ny\n\n~/x\n\nn\n"
    # A piped stdout on Windows uses the ANSI code page, which cannot encode the
    # first-run greeting's emoji; a real console is UTF-8, so pipe UTF-8 too.
    env = dict(os.environ, HOME=str(home), USERPROFILE=str(home), COLUMNS="1000",
               OPTICS_NO_UPDATE_CHECK="1", DO_NOT_TRACK="1", PYTHONIOENCODING="utf-8")
    ran = subprocess.run(  # nosec B603
        [sys.executable, "-m", "optics_framework.helper.cli", "quickstart"], input=answers, cwd=cwd, env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=120, check=False,
    )

    assert ran.returncode == 0, ran.stdout + ran.stderr
    project = home / "x" / "my-optics-project"
    assert (project / "config.yaml").is_file()
    assert not (cwd / "~").exists()
    dry_run = next(line for line in ran.stdout.splitlines() if "optics dry_run" in line)
    assert dry_run.split("optics dry_run", 1)[1].strip(" │") == str(project)
