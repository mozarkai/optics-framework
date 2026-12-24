from __future__ import annotations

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
    (["dry-run", "demo"], ["demo-project"]),
    (["generate", "demo"], ["demo-project"]),
    (["execute", "--runner", "py"], ["pytest"]),
    (["dry_run", "--output", "js"], ["jsonl"]),
    (["generate", "--framework", "ro"], ["robot"]),
    (["generate", "--output", "demo.t"], ["demo.txt"]),
    (["generate", "--fr"], ["--framework"]),
    (["execute", "--runner", "pytest", "demo"], ["demo-project"]),
    (["execute", "--runner", "=", "pytest", "demo"], ["demo-project"]),
    (["generate", "--framework=robot", "demo"], ["demo-project"]),
    (["generate", "demo-project", ""], ["--framework", "--output", "--on", "-h", "--help"]),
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



def _bash_source_line(home):
    return f"source {(home / '.optics' / 'optics_completion.sh').as_posix()}"


def test_bashrc_sources_the_script_by_a_path_bash_can_read(home, monkeypatch, capsys):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(autocompletion.Confirm, "ask", classmethod(lambda cls, *args, **kwargs: True))

    autocompletion.update_shell_rc("bash")

    bashrc = (home / ".bashrc").read_text(encoding="utf-8")
    assert bashrc.splitlines()[-1] == _bash_source_line(home)
    assert "\\" not in bashrc
    autocompletion.update_shell_rc("bash")
    assert (home / ".bashrc").read_text(encoding="utf-8") == bashrc
    assert capsys.readouterr().out.splitlines()[-1] == f"Autocompletion already enabled in {home / '.bashrc'}"


def _no_answer(cls, *args, **kwargs):
    raise EOFError("EOF when reading a line")


@pytest.mark.parametrize(("isatty", "ask"), [
    (False, None),
    (True, _no_answer),
])
def test_no_answer_prints_the_source_line_and_leaves_the_rc_file_untouched(home, monkeypatch, capsys, isatty, ask):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: isatty)
    if ask is not None:
        monkeypatch.setattr(autocompletion.Confirm, "ask", classmethod(ask))

    autocompletion.update_shell_rc("bash")

    assert not (home / ".bashrc").exists()
    assert capsys.readouterr().out.splitlines()[-1].strip() == _bash_source_line(home)
