from __future__ import annotations

import io
import subprocess  # nosec B404
import sys
from unittest.mock import patch

import pytest
import yaml

from optics_framework.helper import cli
from tests.conftest import set_home


def _run(argv):
    """Run cli.main() against a fake argv."""
    with patch.object(cli.sys, "argv", ["optics", *argv]):
        cli.main()


def _cp1252_stdout(monkeypatch):
    """Swap in the stdout a piped or redirected Windows process gets; returns a reader of what it was sent.

    Called from the test body: pytest puts its own capture back on sys.stdout between setup and call."""
    stream = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", stream)

    def read() -> str:
        stream.flush()
        return stream.buffer.getvalue().decode("cp1252")
    return read


class TestStdoutThatCannotEncode:
    def test_the_first_bare_run_prints_its_welcome(self, monkeypatch, tmp_path):
        set_home(monkeypatch, tmp_path)
        monkeypatch.delenv("OPTICS_HOME", raising=False)
        printed = _cp1252_stdout(monkeypatch)

        _run([])

        shown = printed()
        assert "First time here?" in shown
        assert "? First time here?" not in shown

    def test_init_creates_a_project_whose_name_stdout_cannot_encode(self, monkeypatch, tmp_path):
        name = "परीक्षण"
        printed = _cp1252_stdout(monkeypatch)

        _run(["init", name, "--path", str(tmp_path), "--template", "browser"])

        config = yaml.safe_load((tmp_path / name / "config.yaml").read_text(encoding="utf-8"))
        assert config["driver_sources"]
        assert "Project ready at:" in printed()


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
