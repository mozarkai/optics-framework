import csv
import io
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
], ids=["extra_columns", "reordered_crlf", "cells_past_header_no_final_newline", "crlf_inside_a_quoted_cell", "cr_only"])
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
    added = list(csv.DictReader(io.StringIO(written, newline="")))[-1]
    assert {key.lower(): value for key, value in added.items() if value} == {"test_case": "Checkout", "test_step": "Pay"}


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


@pytest.mark.parametrize(("content", "device"), [
    ("name,steps\nLogin,Open App\n", None),
    ("\ntest_case,test_step\nLogin,Open App\n", None),
    ("test_case,test_step\nLogin,Open App\n", "PH1"),
], ids=["other_columns", "blank_first_line", "device_without_device_column"])
def test_save_refuses_a_test_cases_file_without_its_columns_and_writes_nothing(tmp_path, driverless_session, content, device):
    test_cases = tmp_path / "test_cases" / "test_cases.csv"
    test_cases.parent.mkdir()
    test_cases.write_text(content)
    c = _Controller(str(tmp_path), driverless_session())
    c.device = device
    c.recorded = [("launch_app", [])]

    with pytest.raises(OpticsError) as exc:
        c.save("Checkout", "Pay")

    assert exc.value.code == Code.E0503
    assert test_cases.read_text() == content
    assert not (tmp_path / "modules" / "modules.csv").exists()
    assert c.recorded, "a refused save keeps the recording"
