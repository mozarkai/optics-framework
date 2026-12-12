"""Live recording uses the same conflict-safe transaction as other project editors."""

import pytest

from optics_framework.common import safe_fs
from optics_framework.common.error import OpticsError
from optics_framework.helper.live import LiveController


def _controller(tmp_path):
    live = LiveController.__new__(LiveController)
    live.folder_path = str(tmp_path)
    live.device = None
    live.recorded = [("get_text", ["${Checkout}"])]
    live._agent_elements = {"Checkout"}
    live._artifacts_dir = str(tmp_path / "no_artifacts")
    live._unsaved_stores = {}
    live.saved = False
    live.ensure_elements_loaded = lambda: None
    live._find_elements_csv = lambda: None
    live._elements_to_save = lambda present, only=None: iter([("Checkout", "#checkout")])
    return live


def test_live_save_commits_all_three_csv_files(tmp_path):
    live = _controller(tmp_path)

    saved = live.save("Checkout scenario", "Checkout module")

    assert saved.test_case == "Checkout scenario"
    assert saved.module_name == "Checkout module"
    assert "Get Text" in (tmp_path / "modules" / "modules.csv").read_text(encoding="utf-8")
    assert "Checkout module" in (tmp_path / "test_cases" / "test_cases.csv").read_text(encoding="utf-8")
    assert "Checkout,#checkout" in (tmp_path / "elements" / "elements.csv").read_text(encoding="utf-8")
    assert live.recorded == []


def test_live_save_rolls_back_before_later_csv_write_fails(tmp_path, monkeypatch):
    live = _controller(tmp_path)
    original = safe_fs.write_text

    def fail_on_test_cases(path, text, root=None):
        if path.name == "test_cases.csv":
            raise OSError("injected second-file failure")
        return original(path, text, root=root)

    monkeypatch.setattr(safe_fs, "write_text", fail_on_test_cases)
    with pytest.raises(OpticsError, match="injected second-file failure"):
        live.save("Checkout scenario", "Checkout module")

    assert not (tmp_path / "modules" / "modules.csv").exists()
    assert not (tmp_path / "test_cases" / "test_cases.csv").exists()
    assert not (tmp_path / "elements" / "elements.csv").exists()
    assert len(live.recorded) == 1


def test_live_save_rejects_csv_selected_as_both_modules_and_elements(tmp_path):
    live = _controller(tmp_path)
    del live._find_elements_csv
    live._elements_to_save = lambda present, only=None: iter(())
    module = tmp_path / "modules" / "modules.csv"
    module.parent.mkdir()
    original = b"module_name,module_step,element_name,element_id\n"
    module.write_bytes(original)
    recorded = list(live.recorded)

    with pytest.raises(OpticsError, match="distinct"):
        live.save("Checkout scenario", "Checkout module")

    assert module.read_bytes() == original
    assert not (tmp_path / "test_cases" / "test_cases.csv").exists()
    assert live.recorded == recorded
