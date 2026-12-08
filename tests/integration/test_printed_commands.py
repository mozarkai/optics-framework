"""The `optics <command> <folder>` lines Optics prints run as printed when pasted into a shell, whatever the folder is called."""
import os
import re
import shlex
import subprocess  # nosec B404
import sys

import pytest

pytestmark = [
    pytest.mark.black_box,
    pytest.mark.skipif(os.name == "nt", reason="Optics prints these lines for cmd.exe there, which shlex does not split"),
]

NAME = "My Proj ü"
COMMAND = re.compile(r"optics (?:configure|dry_run|execute|doctor|live) [^`│\n]*")
CLI = [sys.executable, "-m", "optics_framework.helper.cli"]


def _run(command: list[str] | str, shell: bool = False, cwd: str | None = None) -> subprocess.CompletedProcess:
    # A wide console keeps rich from wrapping a long folder path onto the next panel line.
    env = {**os.environ, "COLUMNS": "1000"}
    return subprocess.run(command, shell=shell, capture_output=True, text=True, encoding="utf-8",  # nosec B602 B603
                          env=env, timeout=120, check=False, cwd=cwd)


def printed(output: str) -> list[str]:
    return [found.rstrip() for found in COMMAND.findall(output)]


def paste(line: str, cwd: str | None = None) -> subprocess.CompletedProcess:
    """Run a printed line in the shell, as a user who pastes it does, with this checkout's CLI as `optics`."""
    return _run(line.replace("optics", shlex.join(CLI), 1), shell=True, cwd=cwd)


def test_the_next_steps_of_a_new_project_run_as_printed(tmp_path):
    made = _run([*CLI, "init", NAME, "--path", str(tmp_path), "--template", "browser"])
    assert made.returncode == 0, made.stderr
    project = str(tmp_path / NAME)
    lines = printed(made.stdout)
    assert [shlex.split(line) for line in lines] == [["optics", "dry_run", project], ["optics", "execute", project]]

    checked = paste(lines[0])
    assert checked.returncode == 0, checked.stderr
    assert 'test case "Browser Suite Teardown"' in checked.stdout


def test_the_command_a_run_that_cannot_start_suggests_runs_as_printed(tmp_path):
    made = _run([*CLI, "init", NAME, "--path", str(tmp_path)])
    assert made.returncode == 0, made.stderr
    project = str(tmp_path / NAME)
    lines = printed(made.stdout)
    assert [shlex.split(line) for line in lines] == [["optics", "configure", project], ["optics", "dry_run", project]]

    empty = paste(lines[1])
    assert "E0702" in empty.stderr, empty.stderr
    assert [shlex.split(line) for line in printed(empty.stderr)] == [["optics", "dry_run", project]]


def test_the_rerun_a_run_that_cannot_reach_its_server_suggests_runs_as_printed(tmp_path):
    """A folder named with a leading dash, given as typed: the hint must not print it where argparse reads an option."""
    project = tmp_path / "-Demo"
    project.mkdir()
    (project / "config.yaml").write_text(
        "driver_sources:\n  - selenium: {enabled: true, url: 'http://127.0.0.1:9/wd/hub', capabilities: {browserName: chrome}}\n"
        "elements_sources:\n  - selenium_find_element: {enabled: true}\n", encoding="utf-8")
    (project / "test_cases.csv").write_text("test_case,test_step\nOpen,Open Page\n", encoding="utf-8")
    (project / "modules.csv").write_text("module_name,module_step,param_1\nOpen Page,Launch App,https://example.com\n", encoding="utf-8")

    stopped = _run([*CLI, "execute", "--", "-Demo"], cwd=str(tmp_path))
    lines = printed(stopped.stdout + stopped.stderr)
    assert [shlex.split(line) for line in lines] == [["optics", "execute", str(project)]], stopped.stdout + stopped.stderr

    again = paste(lines[0], cwd=str(tmp_path))
    assert "No Selenium/WebDriver server reachable" in again.stdout + again.stderr, again.stderr
