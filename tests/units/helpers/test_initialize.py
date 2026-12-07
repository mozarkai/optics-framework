from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from optics_framework.common.config_handler import Config, load_project_yaml, resolve_config_file
from optics_framework.helper import initialize
from optics_framework.helper.initialize import _template_choices, create_project

_STARTER_MARKER = "# Optics Framework project configuration."


def _args(name, **kw):
    """A minimal args namespace matching the create_project attribute contract."""
    return SimpleNamespace(
        name=name,
        path=kw.get("path"),
        force=kw.get("force", False),
        template=kw.get("template"),
        git_init=kw.get("git_init", False),
    )


class _TerminalLikeStdin:
    """A stdin that reports a terminal but hands out only ``lines``, then end of file.

    This is what ``< /dev/null`` looks like on Windows: the NUL device is a character
    device, so ``isatty()`` and ``readable()`` are both True while ``readline()`` returns
    ``""`` at once. A real terminal differs in the answers it can still hand out, not in
    these flags.
    """

    def __init__(self, *lines: str) -> None:
        self._lines = list(lines)

    def isatty(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def readline(self) -> str:
        return self._lines.pop(0) if self._lines else ""


class TestCreateProject:
    @pytest.mark.parametrize("template", [None, "android", "mobile_web"])
    def test_config_keeps_the_project_name_after_the_folder_is_renamed(self, tmp_path, monkeypatch, template):
        monkeypatch.delenv("UNSET", raising=False)
        create_project(_args("checkout$UNSET", path=str(tmp_path), template=template))
        moved = (tmp_path / "checkout$UNSET").rename(tmp_path / "test-script")

        config = Config(**resolve_config_file(load_project_yaml(str(moved / "config.yaml")), str(moved)))
        assert config.name == "checkout$UNSET"
        assert config.driver_sources


class TestForce:
    @pytest.mark.parametrize("name", [".", ".."])
    def test_force_refuses_to_delete_the_folder_it_runs_in(self, tmp_path, monkeypatch, name):
        work = tmp_path / "work"
        work.mkdir()
        (work / "notes.txt").write_text("mine")
        monkeypatch.chdir(work)
        args = _args(name, force=True)

        with pytest.raises(ValueError, match="current folder"):
            create_project(args, pick_template=False)

        assert (work / "notes.txt").read_text() == "mine"

    def test_force_refuses_differently_cased_ancestor_on_case_insensitive_fs(self, tmp_path, monkeypatch):
        work = tmp_path / "WorkDir"
        sub = work / "SubDir"
        sub.mkdir(parents=True)
        if not (tmp_path / "workdir").exists():
            pytest.skip("filesystem is case-sensitive")
        (sub / "notes.txt").write_text("mine")
        monkeypatch.chdir(sub)
        args = _args("workdir", path=str(tmp_path), force=True)

        with pytest.raises(ValueError, match="current folder"):
            create_project(args, pick_template=False)

        assert (sub / "notes.txt").read_text() == "mine"

    def test_force_refuses_symlinked_current_folder(self, tmp_path, monkeypatch):
        work = tmp_path / "work"
        work.mkdir()
        (work / "notes.txt").write_text("mine")
        link = tmp_path / "work-link"
        try:
            link.symlink_to(work, target_is_directory=True)
        except OSError:
            pytest.skip("symlinks are not permitted in this environment")
        monkeypatch.chdir(work)
        args = _args("work-link", path=str(tmp_path), force=True)

        with pytest.raises(ValueError, match="current folder"):
            create_project(args, pick_template=False)

        assert (work / "notes.txt").read_text() == "mine"

    def test_force_refuses_when_the_current_folder_cannot_be_checked(self, tmp_path, monkeypatch):
        locked = tmp_path / "locked"
        work = locked / "work"
        sibling = tmp_path / "existing"
        work.mkdir(parents=True)
        sibling.mkdir()
        (sibling / "keep.txt").write_text("mine")
        monkeypatch.chdir(work)
        args = _args("existing", path=str(tmp_path), force=True)
        locked.chmod(0)
        try:
            if os.access(work, os.F_OK):
                pytest.skip("permissions are not enforced for this user")
            with pytest.raises(ValueError, match="could not check"):
                create_project(args, pick_template=False)
        finally:
            locked.chmod(0o755)

        assert (sibling / "keep.txt").read_text() == "mine"

    def test_force_replaces_an_existing_sibling_folder(self, tmp_path, monkeypatch):
        work = tmp_path / "work"
        sibling = tmp_path / "existing"
        work.mkdir()
        sibling.mkdir()
        (sibling / "stale.txt").write_text("old")
        monkeypatch.chdir(work)

        create_project(_args("existing", path=str(tmp_path), force=True), pick_template=False)

        assert not (sibling / "stale.txt").exists()
        assert (sibling / "config.yaml").is_file()


class TestNonInteractivePicker:
    """``optics init`` with no ``--template`` and no answer to give must not crash.

    ``< /dev/null`` (and a service that hands the process a NUL stdin) still reports a
    terminal on Windows, so the picker ran, read nothing and raised ``EOFError``, which the
    CLI showed as ``Unexpected error (EOFError)``. The documented fallback is a blank
    project; a blank answer at the prompt still cancels.
    """

    def _copy_recorder(self, monkeypatch):
        copied = []

        def copy(project_path, template):
            copied.append(template)
            os.makedirs(project_path, exist_ok=True)
            return True

        monkeypatch.setattr(initialize, "_copy_template", copy)
        return copied

    def test_end_of_input_starts_a_blank_project(self, tmp_path, monkeypatch, capsys):
        copied = self._copy_recorder(monkeypatch)
        monkeypatch.setattr("sys.stdin", _TerminalLikeStdin())

        create_project(_args("demo", path=str(tmp_path)))

        created = tmp_path / "demo"
        assert copied == []
        assert _STARTER_MARKER in created.joinpath("config.yaml").read_text(encoding="utf-8")
        assert created.joinpath("test_cases", "test_cases.csv").is_file()
        assert "No input available" in capsys.readouterr().out

    def test_end_of_input_takes_the_blank_choice_of_the_picker(self, tmp_path, monkeypatch):
        copied = self._copy_recorder(monkeypatch)
        monkeypatch.setattr("sys.stdin", _TerminalLikeStdin("1\n"))

        create_project(_args("demo", path=str(tmp_path)))

        assert copied == []
        assert _STARTER_MARKER in (tmp_path / "demo" / "config.yaml").read_text(encoding="utf-8")

    def test_end_of_input_after_an_invalid_answer_starts_a_blank_project(self, tmp_path, monkeypatch):
        copied = self._copy_recorder(monkeypatch)
        monkeypatch.setattr("sys.stdin", _TerminalLikeStdin("0\n", "words\n"))

        create_project(_args("demo", path=str(tmp_path)))

        assert copied == []
        assert (tmp_path / "demo" / "config.yaml").is_file()

    def test_a_blank_answer_still_cancels(self, tmp_path, monkeypatch, capsys):
        copied = self._copy_recorder(monkeypatch)
        monkeypatch.setattr("sys.stdin", _TerminalLikeStdin("\n"))

        create_project(_args("demo", path=str(tmp_path)))

        assert copied == []
        assert not (tmp_path / "demo").exists()
        assert "Cancelled" in capsys.readouterr().out

    def test_the_number_picked_copies_that_template(self, tmp_path, monkeypatch):
        copied = self._copy_recorder(monkeypatch)
        monkeypatch.setattr("sys.stdin", _TerminalLikeStdin("99\n", "nope\n", "2\n"))

        create_project(_args("demo", path=str(tmp_path)))

        assert copied == [_template_choices()[1][1]]

    def test_an_explicit_template_never_prompts(self, tmp_path, monkeypatch):
        copied = self._copy_recorder(monkeypatch)
        monkeypatch.setattr("sys.stdin", _TerminalLikeStdin("2\n"))

        create_project(_args("demo", path=str(tmp_path), template="android"))

        assert copied == ["android"]
