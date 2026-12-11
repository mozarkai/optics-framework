import csv
import os
from pathlib import Path

import pytest

from optics_framework.common import safe_fs
from optics_framework.common.error import OpticsError
from optics_framework.common.models import ElementData
from optics_framework.helper import project_edit
from optics_framework.helper.live import LiveController, SaveConflictError


class _Controller(LiveController):
    def __init__(self, folder: str, session):
        self.folder_path = folder
        self._artifacts_dir = os.path.join(folder, "no_artifacts")  # absent -> no snapshot
        self.recorded = []
        self.saved = False
        # save() merges these into the project's tracked elements CSV; the flag
        # short-circuits ensure_elements_loaded's own project walk.
        self._elements_loaded = True
        self._agent_elements = set()
        self._secret_names = set()
        self._stored_names = set()
        self._unsaved_stores = {}
        self.session = session


@pytest.fixture
def c(tmp_path, driverless_session):
    return _Controller(str(tmp_path), driverless_session())


def _rows(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def test_duplicate_test_case_name_raises_conflict(c):
    c.recorded = [("launch_app", [])]
    c.save("Shared TC", "mod_a")

    c.recorded = [("scroll", ["down"])]
    with pytest.raises(SaveConflictError) as exc:
        c.save("Shared TC", "mod_b")
    assert ("test case", "Shared TC") in exc.value.conflicts


def _seed_elements_csv(tmp_path, content: str) -> str:
    """Create the scaffold-convention ``test_data/elements.csv``; returns its path."""
    elements_dir = tmp_path / "test_data"
    elements_dir.mkdir()
    elements_path = elements_dir / "elements.csv"
    elements_path.write_text(content, encoding="utf-8")
    return str(elements_path)


def test_resave_appends_no_duplicate_element_rows(tmp_path, driverless_session):
    elements_path = _seed_elements_csv(tmp_path, "Element_Name,Element_ID\nHeading,//h1\n")
    c = _Controller(str(tmp_path), driverless_session(ElementData(elements={
        "Heading": ["//h1"],
        "Submit_Button": ["//button[@type='submit']"],
    })))
    c.recorded = [("launch_app", [])]
    first = c.save("TC", "mod")

    c.recorded = [("scroll", ["down"])]
    second = c.save("TC", "mod", allow_append=True)  # same module -> conflict path opted in

    assert second.elements_path == first.elements_path == elements_path
    assert _rows(second.elements_path) == [
        {"Element_Name": "Heading", "Element_ID": "//h1"},
        {"Element_Name": "Submit_Button", "Element_ID": "//button[@type='submit']"},
    ]


@pytest.mark.parametrize("external_edit", [False, True])
def test_save_failure_keeps_the_recording_and_rolls_back_only_its_own_writes(c, monkeypatch, external_edit):
    c.recorded = [("launch_app", [])]
    first = c.save("Existing", "Open")
    modules, cases = Path(first.modules_path), Path(first.test_cases_path)
    old_modules, old_cases = modules.read_bytes(), cases.read_bytes()
    c.recorded = [("scroll", ["down"])]
    write = safe_fs.write_text

    def fail_second(path, content, root=None, **options):
        if path == cases:
            if external_edit:
                modules.write_bytes(b"external edit")
            raise OSError("disk full")
        return write(path, content, root, **options)

    monkeypatch.setattr(safe_fs, "write_text", fail_second)
    error, message = (OpticsError, "not rolled back.*modules.csv") if external_edit else (OSError, "disk full")
    with pytest.raises(error, match=message):
        c.save("New Case", "Scroll Down")
    assert modules.read_bytes() == (b"external edit" if external_edit else old_modules)
    assert cases.read_bytes() == old_cases
    assert c.recorded == [("scroll", ["down"])]


@pytest.mark.parametrize("section", [b"Modules", b"modules"], ids=["title case", "lowercase"])
def test_save_adds_a_recorded_step_to_yaml_without_rewriting_the_project(c, tmp_path, section):
    suite = tmp_path / "suite.yaml"
    original = (
        b"\xef\xbb\xbf# Keep this comment\r\n" + section
        + b":\r\n  Open:\r\n    - Launch App\r\nTest Cases:\r\n  Smoke:\r\n    - Open\r\n"
    )
    suite.write_bytes(original)
    c.recorded = [("launch_app", ["store_as=app_state"])]

    result = c.save("Smoke", "Open", allow_append=True)

    assert result.appended_module
    assert result.appended_test_case
    assert suite.read_bytes() == original.replace(b"Test Cases:", b"    - Launch App store_as=app_state\r\nTest Cases:")
    assert sorted(path.name for path in tmp_path.iterdir()) == ["suite.yaml"]


def test_save_adds_a_missing_module_section_to_a_yaml_suite(c, tmp_path):
    suite = tmp_path / "suite.yaml"
    original = b"Elements:\n  Heading: //h1\n"
    suite.write_bytes(original)
    c.recorded = [("launch_app", [])]

    c.save("Smoke", "Open")

    assert suite.read_bytes() == original + b"Modules:\n  Open:\n    - Launch App\nTest Cases:\n  Smoke:\n    - Open\n"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["suite.yaml"]


@pytest.mark.parametrize("project_format", ["csv", "yaml"])
def test_saved_variadic_steps_keep_all_arguments_in_order(c, tmp_path, project_format):
    if project_format == "yaml":
        (tmp_path / "suite.yaml").write_text("Modules:\n  Check:\n    - Launch App\n", encoding="utf-8")
    c.recorded = [
        ("run_loop", ["Check", "${user}", "alice|bob", "${city}", "London|Paris"]),
        ("condition", ["1 == 1", "Check", "Else Check", "store_as=result"]),
    ]

    result = c.save("Smoke", "Loop")

    modules = Path(result.modules_path)
    saved = project_edit.read_project({modules.name: modules.read_text(encoding="utf-8")})
    assert saved.modules["Loop"] == [
        ("Run Loop", ["Check", "${user}", "alice|bob", "${city}", "London|Paris"]),
        ("Condition", ["1 == 1", "Check", "Else Check", "store_as=result"]),
    ]
