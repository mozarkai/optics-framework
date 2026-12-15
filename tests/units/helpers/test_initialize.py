from __future__ import annotations

import os
import sys
from types import SimpleNamespace

import pytest

from optics_framework.common.config_handler import Config, load_project_yaml, resolve_config_file
from optics_framework.helper.initialize import create_project, resolve_parent_dotdot


def _args(name, **kw):
    """A minimal args namespace matching the create_project attribute contract."""
    return SimpleNamespace(
        name=name,
        path=kw.get("path"),
        force=kw.get("force", False),
        template=kw.get("template"),
        git_init=kw.get("git_init", False),
    )


class TestCreateProject:
    @pytest.mark.parametrize("template", [None, "android"])
    def test_config_keeps_the_project_name_after_the_folder_is_renamed(self, tmp_path, monkeypatch, template):
        monkeypatch.delenv("UNSET", raising=False)
        create_project(_args("checkout$UNSET", path=str(tmp_path), template=template))
        moved = (tmp_path / "checkout$UNSET").rename(tmp_path / "test-script")

        config = Config(**resolve_config_file(load_project_yaml(str(moved / "config.yaml")), str(moved)))
        assert config.name == "checkout$UNSET"
        assert config.driver_sources


class TestResolveDotdot:
    def test_the_path_quickstart_keeps_is_the_folder_create_project_makes(self, tmp_path):
        typed = os.path.join(str(tmp_path), "stray/../new")

        create_project(_args("stray/../new", path=str(tmp_path)), pick_template=False)

        assert os.path.samefile(resolve_parent_dotdot(typed), tmp_path / "new")
        assert (tmp_path / "new" / "config.yaml").is_file()
        assert not (tmp_path / "stray").exists()

    def test_a_path_without_dots_is_returned_as_typed(self, tmp_path):
        typed = os.path.join(str(tmp_path), "plain", "name")

        assert resolve_parent_dotdot(typed) == typed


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

    @pytest.mark.parametrize("name", ["existing/../existing", "./existing", "existing/"])
    def test_force_replaces_a_folder_named_with_dots_or_a_trailing_slash(self, tmp_path, monkeypatch, name):
        work = tmp_path / "work"
        sibling = tmp_path / "existing"
        work.mkdir()
        sibling.mkdir()
        (sibling / "stale.txt").write_text("old")
        monkeypatch.chdir(work)

        create_project(_args(name, path=str(tmp_path), force=True), pick_template=False)

        assert not (sibling / "stale.txt").exists()
        assert (sibling / "config.yaml").is_file()

    def test_force_with_dots_after_a_symlink_replaces_the_folder_the_os_resolves(self, tmp_path):
        proj, deep = tmp_path / "proj", tmp_path / "real" / "deep"
        deep.mkdir(parents=True)
        proj.mkdir()
        for folder, note in ((tmp_path / "real" / "x", "in the real parent"), (proj / "x", "beside the link")):
            folder.mkdir()
            (folder / "note.txt").write_text(note)
        try:
            (proj / "link").symlink_to(deep, target_is_directory=True)
        except OSError:
            pytest.skip("symlinks are not available")

        create_project(_args("link/../x", path=str(proj), force=True), pick_template=False)

        # POSIX follows the link before the `..`; Windows reads `..` as text, so it names the folder beside the link.
        replaced, kept = (proj / "x", tmp_path / "real" / "x") if sys.platform == "win32" else (tmp_path / "real" / "x", proj / "x")
        assert (replaced / "config.yaml").is_file()
        assert (kept / "note.txt").is_file()

    @pytest.mark.parametrize("name", ["victim/..", "missing/../victim/..", "victim/.", "victim/../"])
    def test_force_refuses_a_name_that_ends_in_a_dot_part_and_removes_nothing(self, tmp_path, monkeypatch, name):
        base, work = tmp_path / "base", tmp_path / "work"
        (base / "victim").mkdir(parents=True)
        work.mkdir()
        (base / "victim" / "f.txt").write_text("mine")
        (base / "other.txt").write_text("mine too")
        monkeypatch.chdir(work)
        args = _args(name, path=str(base), force=True)

        with pytest.raises(ValueError, match="must not end in"):
            create_project(args, pick_template=False)

        assert (base / "victim" / "f.txt").read_text() == "mine"
        assert (base / "other.txt").read_text() == "mine too"

    def test_a_dotted_name_for_an_existing_folder_is_refused_without_creating_anything(self, tmp_path):
        (tmp_path / "existing").mkdir()
        (tmp_path / "existing" / "keep.txt").write_text("mine")

        args = _args("stray/../existing", path=str(tmp_path))

        with pytest.raises(ValueError, match="already exists"):
            create_project(args, pick_template=False)

        assert (tmp_path / "existing" / "keep.txt").read_text() == "mine"
        assert not (tmp_path / "stray").exists()
