"""Image templates resolve to the project's own files in every entry point, and an export carries them."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from optics_framework.common import safe_fs
from optics_framework.common.error import OpticsError
from optics_framework.helper import cli
from optics_framework.helper.execute import discover_templates
from optics_framework.helper.generate import generate_test_file
from optics_framework.optics import Optics

pytestmark = pytest.mark.generate

CONFIG_YAML = """\
driver_sources:
  - appium:
      enabled: true
      url: http://localhost:4723
elements_sources:
  - appium_find_element:
      enabled: true
"""


def _put(path: Path, data: bytes | str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        path.write_bytes(data)
    else:
        path.write_text(data, encoding="utf-8")
    return path


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "shop"
    _put(root / "config.yaml", CONFIG_YAML)
    _put(root / "test_cases" / "test_cases.csv", "test_case,test_step\nPay,Pay Flow\n")
    _put(root / "modules" / "modules.csv", "module_name,module_step,param_1\nPay Flow,Press Element,${pay}\n")
    _put(root / "test_data" / "elements.csv", "Element_Name,Element_ID\npay,pay_button.png\n")
    return root


def _bundle(root: Path) -> Path:
    return root / "generated" / "Tests" / "input_templates"


def _bundled(root: Path) -> dict[str, bytes]:
    bundle = _bundle(root)
    return {p.name: p.read_bytes() for p in bundle.iterdir()} if bundle.is_dir() else {}


def _resolved_bytes(templates) -> dict[str, bytes]:
    return {name: Path(path).read_bytes() for name, path in templates.templates.items()}


class TestExport:
    @pytest.mark.parametrize("relative", [
        "input_templates/pay_button.png",
        "test_data/input_templates/pay_button.png",
        "test_data/screens/checkout/pay_button.png",
        "pay_button.png",
    ])
    def test_a_template_anywhere_in_the_project_is_exported(self, project, relative):
        _put(project / relative, b"pay-v1")
        generate_test_file(str(project))
        assert _bundled(project) == {"pay_button.png": b"pay-v1"}

    def test_templates_from_several_folders_and_every_image_extension_are_exported(self, project):
        files = {
            "input_templates/a.png": b"a", "test_data/input_templates/b.jpg": b"b", "test_data/c.JPEG": b"c",
            "screens/login/d.bmp": b"d", "screens/e.tiff": b"e", "screens/f.tif": b"f",
        }
        for relative, data in files.items():
            _put(project / relative, data)
        _put(project / "screens" / "notes.txt", "not an image")
        generate_test_file(str(project), framework="robot")
        assert _bundled(project) == {Path(r).name: data for r, data in files.items()}

    def test_the_export_holds_the_file_the_project_itself_resolves_a_shared_name_to(self, project):
        _put(project / "input_templates" / "logo.png", b"first")
        _put(project / "test_data" / "logo.png", b"second")
        resolved = _resolved_bytes(discover_templates(str(project)))
        generate_test_file(str(project))
        assert _bundled(project) == resolved

    def test_run_screenshots_and_hidden_folders_are_not_exported(self, project):
        _put(project / "test_data" / "pay_button.png", b"pay")
        _put(project / "execution_output" / "screenshots" / "step_1.png", b"run artefact")
        _put(project / ".venv" / "lib" / "icon.png", b"package file")
        generate_test_file(str(project))
        assert _bundled(project) == {"pay_button.png": b"pay"}

    def test_folders_the_project_file_scan_skips_are_skipped_at_any_depth(self, project):
        _put(project / "test_data" / "pay_button.png", b"pay")
        for folder in ("generated", "execution_output", "__pycache__", ".cache"):
            _put(project / "assets" / folder / f"{folder.strip('._')}.png", b"skipped")
        generate_test_file(str(project))
        assert _bundled(project) == {"pay_button.png": b"pay"}

    def test_a_project_without_templates_gets_no_template_folder(self, project):
        generate_test_file(str(project))
        assert (project / "generated" / "Tests" / "test_shop.py").is_file()
        assert not _bundle(project).exists()

    def test_a_name_also_found_under_an_excluded_folder_is_exported_from_the_source_folders(self, project):
        _put(project / "execution_output" / "screenshots" / "pay_button.png", b"run artefact")
        _put(project / ".cache" / "pay_button.png", b"cached")
        _put(project / "test_data" / "pay_button.png", b"pay")
        generate_test_file(str(project))
        assert _bundled(project) == {"pay_button.png": b"pay"}

    def test_the_exported_suite_finds_its_templates_after_it_is_moved(self, project, tmp_path):
        _put(project / "test_data" / "screens" / "pay_button.png", b"pay-v1")
        generate_test_file(str(project))
        moved = Path(shutil.copytree(project / "generated" / "Tests", tmp_path / "elsewhere" / "Tests"))
        assert _resolved_bytes(Optics().discover_templates(str(moved))) == {"pay_button.png": b"pay-v1"}


class TestRegeneration:
    def test_an_edited_template_is_exported_with_its_new_content(self, project):
        image = _put(project / "test_data" / "pay_button.png", b"pay-v1")
        generate_test_file(str(project))
        image.write_bytes(b"pay-v2")
        generate_test_file(str(project))
        assert _bundled(project) == {"pay_button.png": b"pay-v2"}

    def test_a_deleted_template_leaves_the_export(self, project):
        _put(project / "test_data" / "pay_button.png", b"pay")
        old = _put(project / "input_templates" / "old_logo.png", b"old")
        generate_test_file(str(project))
        old.unlink()
        generate_test_file(str(project))
        assert _bundled(project) == {"pay_button.png": b"pay"}

    def test_removing_every_template_removes_the_exported_copies(self, project):
        _put(project / "input_templates" / "old_logo.png", b"old")
        generate_test_file(str(project))
        shutil.rmtree(project / "input_templates")
        generate_test_file(str(project))
        assert not _bundle(project).exists()

    def test_files_a_user_added_to_the_generated_folder_stay(self, project):
        _put(project / "test_data" / "pay_button.png", b"pay")
        generate_test_file(str(project))
        notes = _put(project / "generated" / "Tests" / "conftest.py", "# my fixtures\n")
        extra = _put(project / "generated" / "Tests" / "fixtures" / "photo.png", b"mine")
        generate_test_file(str(project))
        assert notes.read_text(encoding="utf-8") == "# my fixtures\n"
        assert extra.read_bytes() == b"mine"


class TestRelativeProjectPath:
    """`optics generate shop` passes the path as typed; the export still lands in shop/generated/Tests."""

    @pytest.fixture
    def from_parent(self, project, monkeypatch) -> Path:
        monkeypatch.chdir(project.parent)
        return project

    def test_a_path_relative_to_the_working_folder(self, from_parent):
        _put(from_parent / "test_data" / "pay_button.png", b"pay")
        generate_test_file("shop")
        assert _bundled(from_parent) == {"pay_button.png": b"pay"}
        assert not (from_parent / "generated" / "shop").exists()

    def test_the_cli_with_a_relative_path(self, from_parent, monkeypatch):
        _put(from_parent / "test_data" / "pay_button.png", b"pay")
        monkeypatch.setattr(cli.sys, "argv", ["optics", "generate", "shop"])
        cli.main()
        assert _bundled(from_parent) == {"pay_button.png": b"pay"}
        assert not (from_parent / "generated" / "shop").exists()

    def test_the_current_folder(self, project, monkeypatch):
        _put(project / "test_data" / "pay_button.png", b"pay")
        monkeypatch.chdir(project)
        generate_test_file(".")
        assert _bundled(project) == {"pay_button.png": b"pay"}
        assert sorted(p.name for p in (project / "generated").iterdir()) == ["Tests", "requirements.txt"]

    def test_regenerating_by_a_relative_path_drops_a_removed_template(self, from_parent):
        _put(from_parent / "test_data" / "pay_button.png", b"pay")
        old = _put(from_parent / "input_templates" / "old_logo.png", b"old")
        generate_test_file("shop")
        old.unlink()
        generate_test_file("shop")
        assert _bundled(from_parent) == {"pay_button.png": b"pay"}


def _keep_leftovers(monkeypatch, suffix: str) -> None:
    """Make replace_dir's cleanup of its ``suffix`` sibling fail, as a locked file on Windows would."""
    real = shutil.rmtree

    def rmtree(path, *args, **kwargs):
        if str(path).endswith(suffix):
            if kwargs.get("ignore_errors"):
                return None
            raise OSError(13, "Access is denied")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(safe_fs.shutil, "rmtree", rmtree)


def _leftovers(root: Path, suffix: str) -> list[Path]:
    return [p for p in (root / "generated" / "Tests").iterdir() if p.name.endswith(suffix)]


class TestLeftoverFolders:
    """A sibling folder replace_dir could not remove is never read as a template source.

    Each leftover holds a name the current templates lack, so reading it shows whatever order rglob takes.
    """

    def _regenerated_with_v2(self, project, monkeypatch) -> Path:
        image = _put(project / "input_templates" / "pay_button.png", b"pay-v1")
        retired = _put(project / "input_templates" / "retired.png", b"retired")
        generate_test_file(str(project))
        image.write_bytes(b"pay-v2")
        retired.unlink()
        _keep_leftovers(monkeypatch, ".old")
        generate_test_file(str(project))
        (backup,) = _leftovers(project, ".old")
        assert {p.name: p.read_bytes() for p in backup.iterdir()} == {"pay_button.png": b"pay-v1", "retired.png": b"retired"}
        return image

    @pytest.mark.parametrize("discover", [discover_templates, lambda path: Optics().discover_templates(path)],
                             ids=["optics execute", "Optics SDK"])
    def test_a_backup_left_after_a_replacement_is_not_resolved_in_the_project(self, project, monkeypatch, discover):
        self._regenerated_with_v2(project, monkeypatch)
        assert _resolved_bytes(discover(str(project))) == {"pay_button.png": b"pay-v2"}

    def test_a_backup_left_after_a_replacement_is_not_resolved_by_the_exported_suite(self, project, monkeypatch):
        self._regenerated_with_v2(project, monkeypatch)
        tests = project / "generated" / "Tests"
        assert _resolved_bytes(discover_templates(str(tests))) == {"pay_button.png": b"pay-v2"}

    def test_a_deleted_template_is_not_resolved_from_a_left_backup(self, project, monkeypatch):
        _put(project / "test_data" / "pay_button.png", b"pay")
        old = _put(project / "input_templates" / "old_logo.png", b"old")
        generate_test_file(str(project))
        old.unlink()
        _keep_leftovers(monkeypatch, ".old")
        generate_test_file(str(project))
        assert _leftovers(project, ".old")
        assert set(discover_templates(str(project)).templates) == {"pay_button.png"}
        assert set(discover_templates(str(project / "generated" / "Tests")).templates) == {"pay_button.png"}

    def test_an_abandoned_staging_folder_is_not_resolved(self, project, monkeypatch):
        image = _put(project / "input_templates" / "pay_button.png", b"pay-v1")
        generate_test_file(str(project))
        image.write_bytes(b"pay-v2")
        _put(project / "input_templates" / "new_icon.png", b"new")
        folder = str(project)
        real = os.rename

        def rename(src, dst):
            if str(src).endswith(".new"):
                raise OSError(13, "Access is denied")
            return real(src, dst)

        monkeypatch.setattr(safe_fs.os, "rename", rename)
        _keep_leftovers(monkeypatch, ".new")
        with pytest.raises(ValueError, match="image templates"):
            generate_test_file(folder)
        (staging,) = _leftovers(project, ".new")
        assert {p.name: p.read_bytes() for p in staging.iterdir()} == {"pay_button.png": b"pay-v2", "new_icon.png": b"new"}
        tests = project / "generated" / "Tests"
        assert _resolved_bytes(discover_templates(str(tests))) == {"pay_button.png": b"pay-v1"}

    def test_other_hidden_folders_are_still_discovered(self, project):
        _put(project / ".screens" / "hidden.png", b"hidden")
        _put(project / "generated" / "Tests" / ".mine" / "own.png", b"own")
        _put(project / "generated" / "Tests" / ".input_templates.backup" / "kept.png", b"kept")
        assert set(discover_templates(str(project)).templates) == {"hidden.png", "own.png", "kept.png"}


class TestSourceResolution:
    """After an export, the project's own images still win over the exported copies."""

    @pytest.mark.parametrize("discover", [discover_templates, lambda path: Optics().discover_templates(path)],
                             ids=["optics execute", "Optics SDK"])
    def test_an_image_edited_after_generate_is_the_one_resolved(self, project, discover):
        image = _put(project / "input_templates" / "pay_button.png", b"pay-v1")
        generate_test_file(str(project))
        image.write_bytes(b"pay-v2")
        assert _resolved_bytes(discover(str(project))) == {"pay_button.png": b"pay-v2"}

    def test_an_image_deleted_after_generate_is_not_resolved_from_the_export(self, project):
        image = _put(project / "input_templates" / "old_logo.png", b"old")
        generate_test_file(str(project))
        image.unlink()
        assert discover_templates(str(project)).templates == {}

    def test_images_kept_elsewhere_in_the_generated_folder_are_still_found(self, project):
        _put(project / "generated" / "fixtures" / "banner.png", b"banner")
        assert _resolved_bytes(discover_templates(str(project))) == {"banner.png": b"banner"}

    def test_run_screenshots_stay_discoverable(self, project):
        _put(project / "execution_output" / "shot.png", b"shot")
        assert _resolved_bytes(discover_templates(str(project))) == {"shot.png": b"shot"}


def _fail_after(count: int):
    real = shutil.copy2
    calls = {"n": 0}

    def copy2(src, dst, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] > count:
            raise OSError(28, "No space left on device")
        return real(src, dst, *args, **kwargs)

    return copy2


class TestFailedExport:
    def _exported_once(self, project: Path) -> tuple[Path, str]:
        _put(project / "input_templates" / "a.png", b"a-v1")
        _put(project / "input_templates" / "b.png", b"b-v1")
        generate_test_file(str(project))
        code = (project / "generated" / "Tests" / "test_shop.py").read_text(encoding="utf-8")
        (project / "input_templates" / "a.png").write_bytes(b"a-v2")
        (project / "input_templates" / "b.png").write_bytes(b"b-v2")
        _put(project / "modules" / "modules.csv", "module_name,module_step,param_1\nPay Flow,Press Element,${pay}\nPay Flow,Sleep,1\n")
        return project / "generated" / "Tests" / "test_shop.py", code

    def test_a_failed_copy_keeps_the_previous_export_whole(self, project, monkeypatch):
        test_file, code = self._exported_once(project)
        folder = str(project)
        monkeypatch.setattr(safe_fs.shutil, "copy2", _fail_after(1))
        with pytest.raises(ValueError, match="image templates"):
            generate_test_file(folder)
        assert _bundled(project) == {"a.png": b"a-v1", "b.png": b"b-v1"}
        assert test_file.read_text(encoding="utf-8") == code
        assert [p.name for p in (project / "generated" / "Tests").iterdir() if p.name.startswith(".")] == []

    def test_a_failed_swap_puts_the_previous_templates_back(self, project, monkeypatch):
        self._exported_once(project)
        folder = str(project)
        real = os.rename

        def rename(src, dst):
            if str(src).endswith(".new"):
                raise OSError(13, "Access is denied")
            return real(src, dst)

        monkeypatch.setattr(safe_fs.os, "rename", rename)
        with pytest.raises(ValueError, match="image templates"):
            generate_test_file(folder)
        assert _bundled(project) == {"a.png": b"a-v1", "b.png": b"b-v1"}

    def test_a_swap_whose_restore_also_fails_says_where_the_previous_templates_are(self, project, monkeypatch):
        self._exported_once(project)
        folder = str(project)
        real = os.rename

        def rename(src, dst):
            if str(src).endswith((".new", ".old")):
                raise OSError(13, "Access is denied")
            return real(src, dst)

        monkeypatch.setattr(safe_fs.os, "rename", rename)
        with pytest.raises(ValueError, match="could not be put back") as exc:
            generate_test_file(folder)
        (backup,) = _leftovers(project, ".old")
        assert str(backup) in str(exc.value)
        assert "Access is denied" in str(exc.value)
        assert {p.name: p.read_bytes() for p in backup.iterdir()} == {"a.png": b"a-v1", "b.png": b"b-v1"}
        assert _leftovers(project, ".new") == []

    def test_a_failed_first_export_leaves_no_template_folder(self, project, monkeypatch):
        _put(project / "input_templates" / "a.png", b"a")
        _put(project / "input_templates" / "b.png", b"b")
        folder = str(project)
        monkeypatch.setattr(safe_fs.shutil, "copy2", _fail_after(1))
        with pytest.raises(ValueError, match="image templates"):
            generate_test_file(folder)
        assert not _bundle(project).exists()
        assert not (project / "generated" / "Tests" / "test_shop.py").exists()

    def test_the_cli_exits_non_zero_and_says_why(self, project, capsys, monkeypatch):
        self._exported_once(project)
        monkeypatch.setattr(safe_fs.shutil, "copy2", _fail_after(0))
        monkeypatch.setattr(cli.sys, "argv", ["optics", "generate", str(project)])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 3
        assert "No space left on device" in capsys.readouterr().err

    def test_a_failed_removal_of_an_obsolete_export_exits_non_zero_and_says_some_may_be_gone(
        self, project, capsys, monkeypatch
    ):
        _put(project / "input_templates" / "a.png", b"a")
        _put(project / "input_templates" / "b.png", b"b")
        generate_test_file(str(project))
        test_file = project / "generated" / "Tests" / "test_shop.py"
        code = test_file.read_text(encoding="utf-8")
        shutil.rmtree(project / "input_templates")
        _put(project / "modules" / "modules.csv", "module_name,module_step,param_1\nPay Flow,Sleep,1\n")

        def rmtree_that_stops_partway(path, *args, **kwargs):
            Path(path, "a.png").unlink()
            raise OSError(13, "Access is denied")

        monkeypatch.setattr(safe_fs.shutil, "rmtree", rmtree_that_stops_partway)
        monkeypatch.setattr(cli.sys, "argv", ["optics", "generate", str(project)])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 3
        err = capsys.readouterr().err
        assert "could not remove" in err
        assert "Access is denied" in err
        assert "may already be deleted" in err
        assert _bundled(project) == {"b.png": b"b"}
        assert test_file.read_text(encoding="utf-8") == code


class TestSymlinks:
    def test_the_export_never_writes_through_a_symlinked_template_folder(self, project, tmp_path):
        _put(project / "test_data" / "pay_button.png", b"pay")
        outside = tmp_path / "outside"
        outside.mkdir()
        (project / "generated" / "Tests").mkdir(parents=True)
        try:
            os.symlink(outside, _bundle(project), target_is_directory=True)
        except OSError:
            pytest.skip("this system does not let the test create a symlink")
        folder = str(project)
        with pytest.raises(OpticsError, match="symlink"):
            generate_test_file(folder)
        assert list(outside.iterdir()) == []
