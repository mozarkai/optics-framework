import csv
import os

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
        self._typed_secrets = set()
        self._stored_names = set()
        self._unsaved_stores = {}
        self.session = session
        # The keywords these tests record, which take no params here.
        self.keyword_map = {"launch_app": lambda: None, "scroll": lambda: None}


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


@pytest.mark.parametrize(
    "test_case,module",
    [
        ("!!!", "mod"),
        ("   ", "mod"),
        ("TC", "@@@"),
        ("Pay Now!", "mod"),
        ("Pay_Now?", "mod"),
        ("TC", "Café Login"),
        ("TC", "../login"),
    ],
)
def test_invalid_names_are_refused_and_nothing_is_written(c, test_case, module):
    c.recorded = [("launch_app", [])]
    with pytest.raises(OpticsError) as exc:
        c.save(test_case, module)
    assert exc.value.code == Code.E0501
    assert c.recorded == [("launch_app", [])]
    assert not os.path.exists(os.path.join(c.folder_path, "modules", "modules.csv"))
    assert not os.path.exists(os.path.join(c.folder_path, "test_cases", "test_cases.csv"))


@pytest.mark.parametrize(
    "test_case,module,expected_tc,expected_mod",
    [
        ("Pay Now", "mod_a", "Pay Now", "mod_a"),
        ("TC", "login_button", "TC", "login_button"),
        ("TC", "A-B", "TC", "A-B"),
        ("  spaced  ", "mod", "spaced", "mod"),
    ],
)
def test_allowed_names_are_saved_as_typed(c, test_case, module, expected_tc, expected_mod):
    c.recorded = [("launch_app", [])]
    result = c.save(test_case, module)
    assert result.test_case == expected_tc
    assert result.module_name == expected_mod
    assert _rows(result.modules_path)[0]["module_name"] == expected_mod
    assert _rows(result.test_cases_path)[0]["test_case"] == expected_tc


@pytest.mark.parametrize(("path", "before", "read", "saved"), [
    ("modules/modules.csv", "module_name,module_step,Param 2,Param 1\nOld,Press Element,b,a\n", "read_modules",
     {"Old": [("Press Element", ["b", "a"])], "New": [("Enter Text", ["${Field}", "hello"])]}),
    ("modules/modules.csv", "module_name,module_step,param_2\nOld,Press Element,a\n", "read_modules",
     {"Old": [("Press Element", ["a"])], "New": [("Enter Text", ["${Field}", "hello"])]}),
    ("test_cases/test_cases.csv", "test_case,test_step,test_step_2\nAdd,Press Seven,Press Eight\n", "read_test_cases",
     {"Add": ["Press Seven", "Press Eight"], "TC": ["New"]}),
], ids=["param columns out of number order", "fewer param columns than params", "a test_step_2 column"])
def test_save_reads_back_as_recorded(tmp_path, driverless_session, path, before, read, saved):
    seeded = tmp_path / path
    seeded.parent.mkdir(parents=True)
    seeded.write_text(before, encoding="utf-8")
    c = _Controller(str(tmp_path), driverless_session(ElementData(elements={"Field": ["id:field"]})))
    c.keyword_map = {"enter_text": lambda element, text: None}
    c.recorded = [("enter_text", ["${Field}", "hello"])]
    c.save("TC", "New")
    assert getattr(CSVDataReader(), read)(str(seeded)) == saved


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
