import pytest

from optics_framework.common import safe_fs
from optics_framework.common.error import OpticsError


def test_stale_snapshot_refuses_the_entire_batch(tmp_path):
    (tmp_path / "existing.csv").write_bytes(b"external\r\n")
    with pytest.raises(OpticsError, match="existing.csv.*changed on disk"):
        safe_fs.write_files(
            tmp_path, {"new.csv": "new", "existing.csv": "planned"},
            {"new.csv": None, "existing.csv": "before"},
        )
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == {"existing.csv": b"external\r\n"}


def test_failed_batch_restores_its_writes_and_names_conflicts(tmp_path, monkeypatch):
    before = {"restore.csv": "\ufeffold\r\n", "edited.csv": "old", "deleted.csv": "old", "new.csv": None, "fail.csv": None}
    for name, content in before.items():
        if content is not None:
            (tmp_path / name).write_bytes(content.encode())
    write = safe_fs.write_text

    def fail_last(path, content, root=None, **options):
        if path.name == "fail.csv":
            (tmp_path / "edited.csv").write_bytes(b"external")
            (tmp_path / "deleted.csv").unlink()
            raise OSError("disk full")
        return write(path, content, root, **options)

    monkeypatch.setattr(safe_fs, "write_text", fail_last)
    planned = dict.fromkeys(before, "saved\r\n")
    with pytest.raises(OpticsError, match="not rolled back: deleted.csv, edited.csv") as error:
        safe_fs.write_files(tmp_path, planned, before)
    assert isinstance(error.value.__cause__, OSError)
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == {
        "restore.csv": b"\xef\xbb\xbfold\r\n", "edited.csv": b"external",
    }


def test_symlinked_parent_refuses_batch_before_writing(tmp_path):
    outside = tmp_path / "other"
    outside.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    try:
        (project / "linked").symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Creating symlinks is unavailable: {exc}")
    with pytest.raises(OpticsError, match="symlink"):
        safe_fs.write_files(
            project, {"first.csv": "first", "linked/file.csv": "linked"},
            {"first.csv": None, "linked/file.csv": None},
        )
    assert sorted(path.name for path in project.iterdir()) == ["linked"]
    assert list(outside.iterdir()) == []
