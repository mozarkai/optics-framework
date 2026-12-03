"""optics dry_run on a project folder whose files are written wrong: the run stops and names the file to fix."""
import pytest

pytestmark = pytest.mark.black_box

CONFIG = """driver_sources:
  - appium:
      enabled: true
      url: "http://127.0.0.1:4723"
      capabilities:
        platformName: Mac
        automationName: Xa11y
        app: com.apple.calculator
elements_sources:
  - appium_find_element:
      enabled: true
"""


@pytest.fixture
def dry_run(cli):
    return lambda folder: cli("dry_run", str(folder), "--no-use-printer")


# Longer than a log's 80 columns, so a message that names a file in it must keep the path whole.
LONG_FOLDER = "a-project-folder-whose-path-is-longer-than-a-log-line-of-eighty-columns"


@pytest.fixture
def project(request, tmp_path):
    folder = tmp_path / getattr(request, "param", LONG_FOLDER)
    folder.mkdir()
    (folder / "config.yaml").write_text(CONFIG)
    (folder / "test_cases.csv").write_text("test_case,test_step\nAdd,Press Seven\n")
    (folder / "modules.csv").write_text("module_name,module_step,param_1\nPress Seven,Press Element,${Seven}\n")
    return folder


@pytest.mark.parametrize(("project", "force_color"), [
    (LONG_FOLDER, False),
    (LONG_FOLDER, True),
    ("测试项目文件夹" * 8, False),
], ids=["plain_log", "colour_forced", "double_width_path"], indirect=["project"])
def test_an_elements_file_without_a_locator_column_stops_the_run(project, dry_run, monkeypatch, force_color):
    if force_color:
        monkeypatch.setenv("FORCE_COLOR", "1")
    (project / "elements.csv").write_text("Element_Name,Element_Locator\nSeven,//button[@id='Seven']\n")
    result = dry_run(project)
    assert result.returncode != 0
    assert str(project / "elements.csv") in result.stderr
    assert "Element_ID" in result.stderr
    assert not (project / "execution_output" / "junit_output.xml").exists()


@pytest.mark.parametrize(("name", "content"), [
    (None, None),
    ("products.csv", b"element_name,price\nmilk,2\n"),
    ("export.csv", b"\xff\xfe\x00binary"),
], ids=["locator_column", "data_file_with_element_name", "binary_csv"])
def test_an_elements_file_resolves_beside_other_csv_files(project, dry_run, name, content):
    (project / "elements.csv").write_text("Element_Name,Element_ID\nSeven,//button[@id='Seven']\n")
    if name:
        (project / name).write_bytes(content)
    assert dry_run(project).returncode == 0


def test_a_step_without_the_params_its_keyword_needs_fails(project, dry_run):
    (project / "elements.csv").write_text("Element_Name,Element_ID\nSeven,//button[@id='Seven']\n")
    (project / "modules.csv").write_text("module_name,module_step,param_1\nPress Seven,Press Element,\n")
    assert dry_run(project).returncode != 0
    junit = (project / "execution_output" / "junit_output.xml").read_text()
    assert "E0403" in junit
    assert "'element'" in junit


def test_a_passed_dry_run_says_what_it_did_not_check(project, dry_run):
    (project / "elements.csv").write_text("Element_Name,Element_ID\nSeven,//button[@id='Seven']\n")
    result = dry_run(project)
    assert result.returncode == 0
    assert "does not check locators" in result.stdout


def test_a_value_that_holds_a_reference_is_substituted_once(project, dry_run):
    (project / "elements.csv").write_text("Element_Name,Element_ID\nsnippet,${literal}\n")
    (project / "modules.csv").write_text("module_name,module_step,param_1\nPress Seven,Enter Text Direct,prefix ${snippet}\n")
    assert dry_run(project).returncode == 0
