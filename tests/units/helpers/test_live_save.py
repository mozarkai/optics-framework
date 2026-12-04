import csv
import os
from types import SimpleNamespace

import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import ElementData
from optics_framework.common.runner.data_reader import CSVDataReader
from optics_framework.helper.live import LiveController, SaveConflictError


class _Controller(LiveController):
    def __init__(self, folder: str, elements: ElementData | None = None, agent: set[str] | None = None):
        self.folder_path = folder
        self._artifacts_dir = os.path.join(folder, "no_artifacts")  # absent -> no snapshot
        self.recorded = []
        self.saved = False
        # save() merges these into the project's tracked elements CSV; the flag
        # short-circuits ensure_elements_loaded's own project walk.
        self._elements_loaded = True
        self._agent_elements = agent or set()
        self._secret_names = set()
        self.session = SimpleNamespace(elements=elements if elements is not None else ElementData())


@pytest.fixture
def c(tmp_path):
    return _Controller(str(tmp_path))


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
    "test_case,module,message",
    [("!!!", "mod", "Invalid test case"), ("TC", "@@@", "Invalid module")],
)
def test_invalid_names_are_refused(c, test_case, module, message):
    c.recorded = [("launch_app", [])]
    with pytest.raises(OpticsError) as exc:
        c.save(test_case, module)
    assert exc.value.code == Code.E0501
    assert message in str(exc.value)


def _seed_elements_csv(tmp_path, content: str) -> str:
    """Create the scaffold-convention ``test_data/elements.csv``; returns its path."""
    elements_dir = tmp_path / "test_data"
    elements_dir.mkdir()
    elements_path = elements_dir / "elements.csv"
    elements_path.write_text(content, encoding="utf-8")
    return str(elements_path)


def test_resave_appends_no_duplicate_element_rows(tmp_path):
    elements_path = _seed_elements_csv(tmp_path, "Element_Name,Element_ID\nHeading,//h1\n")
    c = _Controller(str(tmp_path), ElementData(elements={
        "Heading": ["//h1"],
        "Submit_Button": ["//button[@type='submit']"],
    }))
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
    ],
    ids=[
        "param columns out of number order",
        "fewer param columns than params",
        "a locator column before the name column",
        "a blank elements file",
    ],
)
def test_save_reads_back_as_recorded(tmp_path, path, before, read, saved):
    seeded = tmp_path / path
    seeded.parent.mkdir(parents=True)
    seeded.write_text(before, encoding="utf-8")
    c = _Controller(str(tmp_path), ElementData(elements={"Heading": ["//h1"], "Field": ["id:field"]}), agent={"Field"})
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
def test_save_refuses_an_elements_file_before_writing_any_file(tmp_path, path, before):
    seeded = tmp_path / path
    seeded.parent.mkdir(parents=True)
    seeded.write_text(before, encoding="utf-8")
    c = _Controller(str(tmp_path), ElementData(elements={"Field": ["id:field"]}), agent={"Field"})
    c.recorded = [("press_element", ["${Field}"])]
    with pytest.raises(OpticsError) as exc:
        c.save("TC", "New")
    assert exc.value.code == Code.E0503
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*.csv")) == [path]
    assert seeded.read_text(encoding="utf-8") == before
    assert c.recorded == [("press_element", ["${Field}"])]


def test_save_with_no_elements_leaves_the_elements_file_unread(tmp_path):
    seeded = tmp_path / "elements" / "elements.csv"
    seeded.parent.mkdir()
    seeded.write_bytes("Element_Name,Element_ID\ncafé,//h1\n".encode("latin-1"))
    c = _Controller(str(tmp_path))
    c.recorded = [("launch_app", [])]
    c.save("TC", "New")
    assert CSVDataReader().read_modules(str(tmp_path / "modules" / "modules.csv")) == {"New": [("Launch App", [])]}
    assert seeded.read_bytes() == "Element_Name,Element_ID\ncafé,//h1\n".encode("latin-1")
