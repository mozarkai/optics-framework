from __future__ import annotations

import os
from types import SimpleNamespace

import pytest
import yaml

from optics_framework.common.config_handler import Config, load_project_yaml, resolve_config_file
from optics_framework.helper import quickstart
from optics_framework.helper.initialize import create_project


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


def test_quickstart_with_enter_at_each_prompt_tests_the_settings_app_of_the_sample(monkeypatch, cli, typed, tmp_path):
    monkeypatch.setattr(quickstart, "install_extras", lambda requests: (False, "skipped"))
    monkeypatch.setattr(quickstart.execute, "run_project", lambda folder: False)
    typed("", "", "", "", "proj", str(tmp_path), *[""] * 12)

    result = cli("quickstart")

    config = yaml.safe_load((tmp_path / "proj" / "config.yaml").read_text(encoding="utf-8"))
    assert config["driver_sources"][0]["appium"]["capabilities"]["appPackage"] == "com.android.settings", result.stdout
    assert "To test your own app, change the app in it." in result.stdout
