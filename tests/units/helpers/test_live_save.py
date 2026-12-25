import csv
import os

import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import ElementData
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


@pytest.mark.parametrize("name,body", [
    ("flows/login.csv", "module_name,module_step,param_1\nLogin,Press Element,ok\n"),
    ("flows/login.yaml", "modules:\n  Login:\n    - Press Element ok\n"),
])
def test_a_module_another_file_defines_is_not_saved_again(c, name, body):
    path = os.path.join(c.folder_path, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)
    c.recorded = [("launch_app", [])]
    with pytest.raises(OpticsError) as exc:
        c.save("TC", "Login", allow_append=True)
    assert exc.value.code == Code.E0503
    assert exc.value.message == f"Module 'Login' is defined in {name}; saving it to modules/modules.csv would define it twice."
    assert c.recorded == [("launch_app", [])]
    assert not os.path.exists(os.path.join(c.folder_path, "modules", "modules.csv"))
    c.save("TC", "Login again")
    assert [row["module_name"] for row in _rows(os.path.join(c.folder_path, "modules", "modules.csv"))] == ["Login again"]


@pytest.mark.parametrize("files,code", [
    ({"elements.csv": "Element_Name,Element_Locator\nlogin,//button\n"}, Code.E0503),
    ({"flows/a.yaml": "modules:\n  ${Login}:\n    - Press Element ok\n",
      "flows/b.yaml": "modules:\n  Caller:\n    - ${Login}\n"}, None),
    ({"flows/a.yaml": "modules:\n  Fresh:\n    - Press Element ok\n  Fresh:\n    - Press Element no\n"}, Code.E0501),
    ({"flows/a.yaml": "modules: [\n"}, None),
], ids=["a file the run refuses", "a module another file's step calls",
        "a YAML file the run refuses", "a YAML file the run skips"])
def test_a_save_reads_only_the_names_and_keeps_the_session(c, files, code):
    for name, body in files.items():
        path = os.path.join(c.folder_path, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(body)
    c.recorded = [("launch_app", [])]
    if code is None:
        assert c.save("TC", "Fresh").module_name == "Fresh"
        return
    with pytest.raises(OpticsError) as exc:
        c.save("TC", "Fresh")
    assert exc.value.code == code
    assert c.recorded == [("launch_app", [])]
