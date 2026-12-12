"""Transactional multi-file writer: stale-checking and safe rollback."""

import pytest

from optics_framework.common import safe_fs
from optics_framework.common.error import OpticsError


def test_batch_write_commits_existing_and_new_files(tmp_path):
    (tmp_path / "one.csv").write_text("old", encoding="utf-8")
    saved = safe_fs.write_files(tmp_path, {"one.csv": "new", "two.csv": "created"}, {"one.csv": "old", "two.csv": None})
    assert saved == [tmp_path / "one.csv", tmp_path / "two.csv"]
    assert (tmp_path / "one.csv").read_text(encoding="utf-8") == "new"
    assert (tmp_path / "two.csv").read_text(encoding="utf-8") == "created"


def test_stale_snapshot_aborts_before_any_write(tmp_path):
    (tmp_path / "one.csv").write_text("edited", encoding="utf-8")
    with pytest.raises(OpticsError, match="changed since"):
        safe_fs.write_files(tmp_path, {"two.csv": "new", "one.csv": "overwrite"}, {"two.csv": None, "one.csv": "old"})
    assert not (tmp_path / "two.csv").exists()
    assert (tmp_path / "one.csv").read_text(encoding="utf-8") == "edited"


def test_mid_batch_failure_restores_existing_and_removes_created(tmp_path, monkeypatch):
    (tmp_path / "one.csv").write_text("original", encoding="utf-8")
    real_write = safe_fs.write_text

    def fail_on_last(path, text, root=None):
        if path.name == "three.csv":
            raise OSError("disk failed")
        return real_write(path, text, root=root)

    monkeypatch.setattr(safe_fs, "write_text", fail_on_last)
    with pytest.raises(OpticsError, match="disk failed"):
        safe_fs.write_files(tmp_path, {"one.csv": "updated", "two.csv": "created", "three.csv": "last"}, {"one.csv": "original", "two.csv": None, "three.csv": None})
    assert (tmp_path / "one.csv").read_text(encoding="utf-8") == "original"
    assert not (tmp_path / "two.csv").exists()
    assert not (tmp_path / "three.csv").exists()


def test_rollback_preserves_external_edit_and_reports_conflict(tmp_path, monkeypatch):
    (tmp_path / "one.csv").write_text("original", encoding="utf-8")
    real_write = safe_fs.write_text

    def concurrent_edit_then_fail(path, text, root=None):
        if path.name == "two.csv":
            (tmp_path / "one.csv").write_text("someone else's change", encoding="utf-8")
            raise OSError("second write failed")
        return real_write(path, text, root=root)

    monkeypatch.setattr(safe_fs, "write_text", concurrent_edit_then_fail)
    with pytest.raises(OpticsError, match="could not roll back.*one.csv"):
        safe_fs.write_files(tmp_path, {"one.csv": "updated", "two.csv": "new"}, {"one.csv": "original", "two.csv": None})
    assert (tmp_path / "one.csv").read_text(encoding="utf-8") == "someone else's change"


def test_rejects_symlink_and_outside_project(tmp_path):
    (tmp_path / "link").symlink_to(tmp_path.parent, target_is_directory=True)
    for target in ("../outside.csv", "link/unsafe.csv"):
        with pytest.raises(OpticsError):
            safe_fs.write_files(tmp_path, {target: "unsafe"}, {target: None})


def test_crlf_snapshot_is_preserved_exactly(tmp_path):
    target = tmp_path / "windows.csv"
    original = "head,value\r\nold,one\r\n"
    target.write_bytes(original.encode("utf-8"))
    safe_fs.write_files(tmp_path, {"windows.csv": "head,value\r\nnew,two\r\n"}, {"windows.csv": original})
    assert target.read_bytes() == b"head,value\r\nnew,two\r\n"


def test_external_removal_is_not_undone_by_rollback(tmp_path, monkeypatch):
    (tmp_path / "one.csv").write_text("original", encoding="utf-8")
    actual_write = safe_fs.write_text

    def remove_then_fail(path, text, root=None):
        if path.name == "two.csv":
            (tmp_path / "one.csv").unlink()
            raise OSError("simulated write error")
        return actual_write(path, text, root=root)

    monkeypatch.setattr(safe_fs, "write_text", remove_then_fail)
    with pytest.raises(OpticsError, match="could not roll back.*one.csv"):
        safe_fs.write_files(
            tmp_path, {"one.csv": "changed", "two.csv": "created"}, {"one.csv": "original", "two.csv": None}
        )
    assert not (tmp_path / "one.csv").exists()


def test_external_change_during_batch_triggers_rollback(tmp_path, monkeypatch):
    (tmp_path / "one.csv").write_text("before", encoding="utf-8")
    (tmp_path / "two.csv").write_text("second before", encoding="utf-8")
    actual_write = safe_fs.write_text

    def edit_second_after_first(path, text, root=None):
        result = actual_write(path, text, root=root)
        if path.name == "one.csv":
            (tmp_path / "two.csv").write_text("external", encoding="utf-8")
        return result

    monkeypatch.setattr(safe_fs, "write_text", edit_second_after_first)
    with pytest.raises(OpticsError, match="changed during save"):
        safe_fs.write_files(
            tmp_path, {"one.csv": "changed", "two.csv": "changed"}, {"one.csv": "before", "two.csv": "second before"}
        )
    assert (tmp_path / "one.csv").read_text(encoding="utf-8") == "before"
    assert (tmp_path / "two.csv").read_text(encoding="utf-8") == "external"
