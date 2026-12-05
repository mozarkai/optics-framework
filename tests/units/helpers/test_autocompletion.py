from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from optics_framework.helper import autocompletion


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    return tmp_path


def _run(capsys, shell):
    """Run update_shell_rc; returns (stdout, whether it asked to edit the shell's rc file)."""
    autocompletion.update_shell_rc(shell=shell)
    out = capsys.readouterr().out
    return out, "Add autocompletion to" in out


def _rc_path(home, shell):
    return home / (".zshrc" if "zsh" in shell else ".bashrc")


@pytest.mark.parametrize("shell, rc_name", [("zsh", ".zshrc"), ("bash", ".bashrc")])
class TestConsentGate:
    def test_non_tty_never_asks_or_writes(self, home, shell, rc_name, monkeypatch, capsys):
        monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))
        out, asked = _run(capsys, shell)
        assert not _rc_path(home, shell).exists()
        assert not asked
        assert "source" in out


class TestDuplicateDetection:
    def test_already_enabled_skips_the_question(self, home, typed, capsys):
        source = (home / ".optics" / "optics_completion.zsh")
        autocompletion.write_completion_scripts()
        rc = home / ".zshrc"
        rc.write_text(f"source {source}\n", encoding="utf-8")
        typed("y")
        out, asked = _run(capsys, "zsh")
        assert not asked
        assert sys.stdin.read() == "y\n"
        assert "already enabled" in out
        assert rc.read_text(encoding="utf-8").count("source ") == 1


@pytest.fixture(scope="module")
def bash():
    path = str(Path(os.environ["ProgramFiles"]) / "Git" / "bin") if sys.platform == "win32" else None
    shell = shutil.which("bash", path=path)
    if shell is None or subprocess.run(
        [shell, "--noprofile", "--norc", "-c", "type mapfile"],
        capture_output=True, timeout=10,
    ).returncode:
        pytest.skip("Bash 4 or newer is required")
    return shell


@pytest.mark.parametrize(("words", "expected"), [
    (["execute", "demo"], ["demo-project"]),
    (["dry_run", "demo"], ["demo-project"]),
    (["dry-run", "demo"], ["demo-project"]),
    (["generate", "demo"], ["demo-project"]),
    (["execute", "--runner", "py"], ["pytest"]),
    (["dry_run", "--output", "js"], ["jsonl"]),
    (["generate", "--framework", "ro"], ["robot"]),
    (["generate", "--output", "demo.t"], ["demo.txt"]),
    (["generate", "--fr"], ["--framework"]),
    (["execute", "--runner", "pytest", "demo"], ["demo-project"]),
    (["execute", "--runner", "=", "pytest", "demo"], ["demo-project"]),
    (["generate", "--framework", "=", "robot", "demo"], ["demo-project"]),
    (["generate", "--framework=robot", "demo"], ["demo-project"]),
    (["generate", "demo-project", ""], ["--framework", "--output", "-h", "--help"]),
    (["execute", "demo-project", "--include", "Case A", "Case B", ""],
     ["--runner", "--output", "--use-printer", "--no-use-printer", "--include", "--exclude", "-h", "--help"]),
])
def test_bash_completes_project_paths_and_option_values(home, bash, words, expected):
    (home / "demo-project").mkdir()
    (home / "demo.txt").touch()
    _, script = autocompletion.write_completion_scripts()
    invoke_completion = b"""
optics() { :; }
_init_completion() {
    cur="${COMP_WORDS[COMP_CWORD]}"
    prev="${COMP_WORDS[COMP_CWORD-1]}"
}
COMP_WORDS=(optics "$@")
COMP_CWORD=$#
_optics_completions
printf '%s\\n' "${COMPREPLY[@]}"
"""
    result = subprocess.run(
        [bash, "--noprofile", "--norc", "-s", "--", *words],
        input=script.read_bytes() + invoke_completion, cwd=home, capture_output=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr.decode()
    assert result.stdout.decode().splitlines() == expected
