import csv
import os

import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import ElementData
from optics_framework.common.runner.data_reader import CSVDataReader
from optics_framework.helper.live import ActionStatus, LiveController, SaveConflictError


class _Controller(LiveController):
    def __init__(self, folder: str, session, agent: set[str] | None = None, *, loaded: bool = True):
        self.folder_path = folder
        self._artifacts_dir = os.path.join(folder, "no_artifacts")  # absent -> no snapshot
        self.recorded = []
        self.saved = False
        # loaded=True skips the project walk, for the save tests that seed the store themselves.
        self._elements_loaded = loaded
        self._elements_refused = False
        self._agent_elements = agent or set()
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


@pytest.mark.parametrize(
    ("path", "before", "read", "saved"),
    [
        (
            "modules/modules.csv",
            "module_name,module_step,Param 2,Param 1\nOld,Press Element,b,a\n",
            CSVDataReader().read_modules,
            {"Old": [("Press Element", ["b", "a"])], "New": [("Enter Text", ["${Field}", "hello"])]},
        ),
        (
            "modules/modules.csv",
            "module_name,module_step,param_2\nOld,Press Element,a\n",
            CSVDataReader().read_modules,
            {"Old": [("Press Element", ["a"])], "New": [("Enter Text", ["${Field}", "hello"])]},
        ),
        (
            "test_data/elements.csv",
            "Element ID,Element Name\n//h1,Heading\n",
            CSVDataReader().read_elements,
            {"Heading": ["//h1"], "Field": ["id:field"]},
        ),
        ("elements/elements.csv", " \n", CSVDataReader().read_elements, {"Field": ["id:field"]}),
        (
            "test_cases/test_cases.csv",
            "test_case,test_step,test_step_2\nAdd,Press Seven,Press Eight\n",
            CSVDataReader().read_test_cases,
            {"Add": ["Press Seven", "Press Eight"], "TC": ["New"]},
        ),
    ],
    ids=[
        "param columns out of number order",
        "fewer param columns than params",
        "a locator column before the name column",
        "a blank elements file",
        "a test_step_2 column",
    ],
)
def test_save_reads_back_as_recorded(tmp_path, driverless_session, path, before, read, saved):
    seeded = tmp_path / path
    seeded.parent.mkdir(parents=True)
    seeded.write_text(before, encoding="utf-8")
    elements = ElementData(elements={"Heading": ["//h1"], "Field": ["id:field"]})
    c = _Controller(str(tmp_path), driverless_session(elements), agent={"Field"})
    c.recorded = [("enter_text", ["${Field}", "hello"])]
    c.save("TC", "New")
    assert read(str(seeded)) == saved


@pytest.mark.parametrize(
    ("path", "before"),
    [
        ("test_data/elements.csv", "Element_Name,Element ID,Element_ID\nHeading,//h1,//h2\n"),
        ("elements/elements.csv", "name,locator\n"),
    ],
    ids=["two columns that read as one", "a file with no elements columns"],
)
def test_save_refuses_an_elements_file_before_writing_any_file(tmp_path, driverless_session, path, before):
    seeded = tmp_path / path
    seeded.parent.mkdir(parents=True)
    seeded.write_text(before, encoding="utf-8")
    c = _Controller(str(tmp_path), driverless_session(ElementData(elements={"Field": ["id:field"]})), agent={"Field"})
    c.recorded = [("press_element", ["${Field}"])]
    with pytest.raises(OpticsError) as exc:
        c.save("TC", "New")
    assert exc.value.code == Code.E0503
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*.csv")) == [path]
    assert seeded.read_text(encoding="utf-8") == before
    assert c.recorded == [("press_element", ["${Field}"])]


def test_a_refused_elements_file_stops_live_until_it_is_fixed(tmp_path, driverless_session):
    (tmp_path / "more.yaml").write_text("elements:\n  Six: //six\n", encoding="utf-8")
    refused = tmp_path / "elements" / "elements.csv"
    refused.parent.mkdir()
    refused.write_text("Element_Name,Element_ID\nSeven,//seven\n,//eight\n", encoding="utf-8")
    c = _Controller(str(tmp_path), driverless_session(ElementData(elements={"Held": ["//held"]})), loaded=False)
    c.keyword_map = {"press_element": lambda element: None}

    result = c.run_keyword("Press Element ${Seven}")

    assert result.status is ActionStatus.FAIL
    assert result.error.code == Code.E0503
    assert c.recorded == []
    assert c.element_names() == ["Held"]

    refused.write_text("Element_Name,Element_ID\nSeven,//seven\nEight,//eight\n", encoding="utf-8")
    c.ensure_elements_loaded()
    assert c.element_names() == ["Eight", "Held", "Seven", "Six"]


def test_save_with_no_elements_leaves_the_elements_file_unread(tmp_path, driverless_session):
    seeded = tmp_path / "elements" / "elements.csv"
    seeded.parent.mkdir()
    seeded.write_bytes("Element_Name,Element_ID\ncafé,//h1\n".encode("latin-1"))
    c = _Controller(str(tmp_path), driverless_session())
    c.recorded = [("launch_app", [])]
    c.save("TC", "New")
    assert CSVDataReader().read_modules(str(tmp_path / "modules" / "modules.csv")) == {"New": [("Launch App", [])]}
    assert seeded.read_bytes() == "Element_Name,Element_ID\ncafé,//h1\n".encode("latin-1")
