from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from optics_framework.helper import autocompletion
from optics_framework.helper.cli import build_parser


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
    (["generate", "demo-project", ""], ["--framework", "--output", "--keep-secrets", "-h", "--help"]),
    (["execute", "demo-project", "--include", "Case A", "Case B", ""],
     ["--runner", "--output", "--use-printer", "--no-use-printer", "--include", "--exclude",
      "--on", "--split", "--repeat", "-h", "--help"]),
    (["dry_run", "demo-project", ""],
     ["--runner", "--output", "--use-printer", "--no-use-printer", "--include", "--exclude", "-h", "--help"]),
    (["execute", "--repeat", ""], []),
    (["execute", "--on", ""], []),
    (["execute", "--on", "pixel", "--repeat", "3", "demo"], ["demo-project"]),
    (["execute", "--on", "pixel", "demo"], []),
    (["execute", "--include", "Case A", "demo"], []),
    (["execute", "--on", "=", "pixel", "demo-project", ""],
     ["--runner", "--output", "--use-printer", "--no-use-printer", "--include", "--exclude",
      "--on", "--split", "--repeat", "-h", "--help"]),
    (["execute", "--on=pixel", "demo-project", ""],
     ["--runner", "--output", "--use-printer", "--no-use-printer", "--include", "--exclude",
      "--on", "--split", "--repeat", "-h", "--help"]),
])
def test_bash_completes_project_paths_and_option_values(home, bash, words, expected):
    (home / "demo-project").mkdir()
    (home / "demo.txt").touch()
    assert _complete(bash, home, words) == expected


def _complete(bash, home, words):
    """What the generated Bash script offers for ``optics <words>``, the last word being the one completed."""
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
if (( ${#COMPREPLY[@]} )); then printf '%s\\n' "${COMPREPLY[@]}"; fi
"""
    result = subprocess.run(
        [bash, "--noprofile", "--norc", "-s", "--", *words],
        input=script.read_bytes() + invoke_completion, cwd=home, capture_output=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr.decode()
    return result.stdout.decode().splitlines()


def _subcommands():
    parser = build_parser()
    return next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction)).choices


def _long_options(subparser):
    return [o for a in subparser._actions for o in a.option_strings if o.startswith("--") and o != "--help"]


def _choices(subparser):
    """Each option's allowed values, and a positional's under ``None``."""
    return {
        (a.option_strings[-1] if a.option_strings else None): [str(getattr(c, "value", c)) for c in a.choices]
        for a in subparser._actions if a.choices
    }


def test_bash_offers_every_subcommand(home, bash):
    assert set(_subcommands()) <= set(_complete(bash, home, [""]))


@pytest.mark.parametrize("command", sorted(_subcommands()))
def test_bash_offers_every_option_the_cli_accepts(home, bash, command):
    subparser = _subcommands()[command]
    offered = _complete(bash, home, [command, "--"])
    assert set(_long_options(subparser)) <= set(offered)
    for option, values in _choices(subparser).items():
        assert set(values) <= set(_complete(bash, home, [command, option, ""] if option else [command, ""]))


def _zsh_block(command):
    """The zsh ``_arguments`` specs for ``command``, or the catch-all ones when it has none."""
    blocks = re.findall(r"^ {8}([\w|-]+|\*)\)\n(.*?);;", autocompletion.ZSH_COMPLETION_CONTENT, re.M | re.S)
    return next(body for names, body in blocks if command in names.split("|") or names == "*")


def _zsh_spec(block, option):
    """The spec line for ``option``, or for the first positional when ``option`` is None."""
    start = r"1:" if option is None else re.escape(option) + r"[=\[]"
    return next((line for line in block.splitlines() if re.match(rf"\s*['\"]\*?{start}", line)), None)


def _zsh_values(spec):
    """The values a spec offers, with a ``${name[@]}`` list read from the top of the script."""
    listed = re.search(r":\(([^)]*)\)['\"]", spec)
    values = listed.group(1) if listed else ""
    array = re.fullmatch(r"\$\{(\w+)\[@\]\}", values)
    if array:
        values = re.search(rf"local -a {array.group(1)}=\(([^)]*)\)", autocompletion.ZSH_COMPLETION_CONTENT).group(1)
    return values.replace('"', "").split()


def test_zsh_offers_every_subcommand():
    listed = re.search(r"_optics_subcommands=\((.*?)\n\)", autocompletion.ZSH_COMPLETION_CONTENT, re.S).group(1)
    assert set(_subcommands()) <= set(re.findall(r"^\s*'([\w-]+):", listed, re.M))


@pytest.mark.parametrize("command", sorted(_subcommands()))
def test_zsh_offers_every_option_the_cli_accepts(command):
    subparser = _subcommands()[command]
    block = _zsh_block(command)
    for option in _long_options(subparser):
        assert _zsh_spec(block, option), f"zsh does not complete {option} for optics {command}"
    for option, values in _choices(subparser).items():
        spec = _zsh_spec(block, option)
        assert spec, f"zsh does not complete {option or 'the first argument'} for optics {command}"
        assert set(values) <= set(_zsh_values(spec)), f"zsh does not offer {values} for optics {command} {option or ''}"
