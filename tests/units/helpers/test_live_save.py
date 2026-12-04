import csv
import os
import re

import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import ElementData
from optics_framework.common.runner.data_reader import CSVDataReader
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

    c.recorded = [("scroll", [])]
    with pytest.raises(SaveConflictError) as exc:
        c.save("Shared TC", "mod_b")
    assert ("test case", "Shared TC") in exc.value.conflicts


def _seed_elements_csv(tmp_path, content: str) -> str:
    """Create the scaffold-convention ``test_data/elements.csv``; returns its path."""
    elements_dir = tmp_path / "test_data"
    elements_dir.mkdir()
    elements_path = elements_dir / "elements.csv"
    elements_path.write_bytes(content.encode("utf-8"))
    return str(elements_path)


def test_resave_appends_no_duplicate_element_rows(tmp_path, driverless_session):
    elements_path = _seed_elements_csv(tmp_path, "Element_Name,Element_ID\nHeading,//h1\n")
    c = _Controller(str(tmp_path), driverless_session(ElementData(elements={
        "Heading": ["//h1"],
        "Submit_Button": ["//button[@type='submit']"],
    })))
    c.recorded = [("launch_app", [])]
    first = c.save("TC", "mod")

    c.recorded = [("scroll", [])]
    second = c.save("TC", "mod", allow_append=True)  # same module -> conflict path opted in

    assert second.elements_path == first.elements_path == elements_path
    assert _rows(second.elements_path) == [
        {"Element_Name": "Heading", "Element_ID": "//h1"},
        {"Element_Name": "Submit_Button", "Element_ID": "//button[@type='submit']"},
    ]


@pytest.mark.parametrize(("original", "breaks"), [
    ("test_case,test_step,test_step_2,notes\nLogin,Open App,Sign In,keep me\n", "\n"),
    ("Test_Step,Test_Case\r\nOpen App,Login\r\n", "\r\n"),
    ("test_case,test_step\nLogin,Open App,Sign In", "\n\n"),
    ('test_case,test_step,notes\nLogin,Open App,"first\r\nsecond"\n', "\n"),
    ("test_case,test_step\rLogin,Open App\r", "\r"),
    ('test_case,test_step,a"b\r\nLogin,Open App,x\r\n', "\r\n"),
    ('test_case,test_step,notes\nLogin,Open App,"say ""hi"",\r\nthen go"\n', "\n"),
], ids=["extra_columns", "reordered_crlf", "cells_past_header_no_final_newline", "crlf_inside_a_quoted_cell", "cr_only",
        "quote_inside_an_unquoted_cell", "escaped_quotes_in_a_quoted_cell"])
def test_save_appends_a_test_case_and_keeps_every_existing_cell(tmp_path, driverless_session, original, breaks):
    test_cases = tmp_path / "test_cases" / "test_cases.csv"
    test_cases.parent.mkdir()
    test_cases.write_bytes(original.encode())
    c = _Controller(str(tmp_path), driverless_session())
    c.recorded = [("launch_app", [])]

    c.save("Checkout", "Pay")

    written = test_cases.read_bytes().decode()
    assert written.startswith(original)
    assert re.sub(r"[^\r\n]", "", written[len(original):]) == breaks, "new rows end as the file's records do"
    cases = CSVDataReader().read_test_cases(str(test_cases))
    assert cases["Checkout"] == ["Pay"]
    assert "Login" in cases


@pytest.mark.parametrize("ending", ["\r\n", "\r"], ids=["crlf", "cr"])
def test_save_appends_elements_in_the_elements_files_line_ending(tmp_path, driverless_session, ending):
    original = f"Element_Name,Element_ID{ending}Heading,//h1{ending}"
    elements_path = _seed_elements_csv(tmp_path, original)
    c = _Controller(str(tmp_path), driverless_session(ElementData(elements={"Heading": ["//h1"], "Pay_Button": ["//button"]})))
    c.recorded = [("launch_app", [])]

    c.save("Checkout", "Pay")

    with open(elements_path, encoding="utf-8", newline="") as fh:
        assert fh.read() == f"{original}Pay_Button,//button{ending}"


def test_save_for_a_device_appends_the_device_and_keeps_the_file(tmp_path, driverless_session):
    original = "test_case,test_step,device\r\nLogin,Open App,PH1\r\n"
    test_cases = tmp_path / "test_cases" / "test_cases.csv"
    test_cases.parent.mkdir()
    test_cases.write_bytes(original.encode())
    c = _Controller(str(tmp_path), driverless_session())
    c.device = "PH2"
    c.recorded = [("launch_app", [])]

    c.save("Login", "Pay", allow_append=True)

    assert test_cases.read_bytes().decode() == original + "Login,Pay,PH2\r\n"


@pytest.mark.parametrize("blank", ["", "\n", "\ufeff", "  \r\n\n"], ids=["empty", "newline", "bom", "whitespace"])
def test_save_into_a_blank_test_cases_file_leaves_one_the_runner_reads(tmp_path, driverless_session, blank):
    test_cases = tmp_path / "test_cases" / "test_cases.csv"
    test_cases.parent.mkdir()
    test_cases.write_text(blank, encoding="utf-8")
    c = _Controller(str(tmp_path), driverless_session())
    c.recorded = [("launch_app", [])]

    c.save("Checkout", "Pay")

    assert CSVDataReader().read_test_cases(str(test_cases)) == {"Checkout": ["Pay"]}


_RUNS_AS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0


def _project_tree(folder):
    """Every path under ``folder``, with a file's bytes, so a made folder counts as a change too."""
    return {path: path.read_bytes() if path.is_file() else None for path in folder.rglob("*")}


@pytest.mark.parametrize(("path", "content", "mode", "code", "device"), [
    ("test_cases/test_cases.csv", "name,steps\nLogin,Open App\n", None, Code.E0503, None),
    ("test_cases/test_cases.csv", "\ntest_case,test_step\nLogin,Open App\n", None, Code.E0503, None),
    ("test_cases/test_cases.csv", '"test_\ncase",test_step\nLogin,Open App\n', None, Code.E0503, None),
    ("test_cases/test_cases.csv", 'test_case,test_step,notes\nLogin,Open App,"oops\n', None, Code.E0503, None),
    ("test_data/elements.csv", "Element_Name,Element_Locator\nHeading,//h1\n", None, Code.E0503, None),
    ("test_data/elements.csv", 'Element_Name,Element_ID\nHeading,"//h1\n', None, Code.E0503, None),
    ("test_cases/test_cases.csv", "test_case,test_step\nLogin,Open App\n", None, Code.E0503, "PH1"),
    pytest.param("test_cases/test_cases.csv", "test_case,test_step\nLogin,Open App\n", 0o444, Code.E0501, None,
                 marks=pytest.mark.skipif(_RUNS_AS_ROOT, reason="root can write a read-only file")),
    pytest.param("elements", None, 0o600, Code.E0501, None,
                 marks=pytest.mark.skipif(_RUNS_AS_ROOT or os.name == "nt", reason="root, and Windows, ignore search permission")),
    ("test_cases/test_cases.csv", None, None, Code.E0501, None),
    ("elements", "not a folder", None, Code.E0501, None),
], ids=["other_columns", "blank_first_line", "quoted_header_line_break", "unclosed_quote",
        "elements_without_element_id", "elements_unclosed_quote", "device_without_device_column", "read_only_test_cases",
        "elements_folder_without_search_permission", "test_cases_csv_is_a_folder", "elements_folder_is_a_file"])
def test_a_refused_save_changes_no_file(tmp_path, driverless_session, path, content, mode, code, device):
    target = tmp_path / path
    target.parent.mkdir(parents=True, exist_ok=True)
    if content is None:
        target.mkdir()
    else:
        target.write_text(content, encoding="utf-8")
    before = _project_tree(tmp_path)
    c = _Controller(str(tmp_path), driverless_session(ElementData(elements={"Pay_Button": ["//button"]})))
    c.device = device
    c.recorded = [("launch_app", []), ("press_element", ["${Pay_Button}"])]

    if mode is not None:
        target.chmod(mode)
    try:
        with pytest.raises(OpticsError) as exc:
            c.save("Checkout", "Pay")
    finally:
        if mode is not None:
            target.chmod(0o755 if target.is_dir() else 0o644)

    assert exc.value.code == code
    assert _project_tree(tmp_path) == before
    assert c.recorded, "a refused save keeps the recording"
