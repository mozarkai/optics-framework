"""optics dry_run on a project folder whose files are written wrong: the run stops and names the file to fix."""
import re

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


@pytest.fixture
def project(tmp_path):
    (tmp_path / "config.yaml").write_text(CONFIG)
    (tmp_path / "test_cases.csv").write_text("test_case,test_step\nAdd,Press Seven\n")
    (tmp_path / "modules.csv").write_text("module_name,module_step,param_1\nPress Seven,Press Element,${Seven}\n")
    return tmp_path


def test_an_elements_file_without_a_locator_column_stops_the_run(project, dry_run):
    (project / "elements.csv").write_text("Element_Name,Element_Locator\nSeven,//button[@id='Seven']\n")
    result = dry_run(project)
    assert result.returncode != 0
    assert "elements.csv" in result.stderr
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


def test_quoted_csv_headers_are_discovered(project, dry_run):
    (project / "test_cases.csv").write_text('"test_case","test_step"\nAdd,Press Seven\n')
    (project / "modules.csv").write_text(
        '"module_name","module_step","param_1"\nPress Seven,Press Element,${Seven}\n'
    )
    (project / "elements.csv").write_text('"Element_Name","Element_ID"\nSeven,//button[@id=\'Seven\']\n')

    result = dry_run(project)

    assert result.returncode == 0, result.stderr


def test_a_passed_dry_run_says_what_it_did_not_check(project, dry_run):
    (project / "elements.csv").write_text("Element_Name,Element_ID\nSeven,//button[@id='Seven']\n")
    result = dry_run(project)
    assert result.returncode == 0
    assert "does not check locators" in result.stdout


def test_a_value_that_holds_a_reference_is_substituted_once(project, dry_run):
    (project / "elements.csv").write_text("Element_Name,Element_ID\nsnippet,${literal}\n")
    (project / "modules.csv").write_text("module_name,module_step,param_1\nPress Seven,Enter Text Direct,prefix ${snippet}\n")
    assert dry_run(project).returncode == 0


API_FILE = """api:
  collections:
    shop:
      name: Shop
      base_url: http://127.0.0.1:9
      apis:
        login:
          name: Sign in
          endpoint: /login
          request:
            method: GET
          expected_result:
            extract:
              profile_id: $.id
        discover:
          name: Discover
          endpoint: /discover
          request:
            method: GET
          expected_result:
            extract:
              bad_id: $.next
              session_token: $.token
"""


@pytest.mark.parametrize(("steps", "codes", "message"), [
    ("Invoke API,shop.login", set(), ""),
    ("Invoke API,${good_id}", set(), ""),
    ("Evaluate,${picked},'shop.login'\nPress Seven,Invoke API,${picked}", set(), ""),
    ("Evaluate,${name},'login'\nPress Seven,Invoke API,shop.${name}", set(), ""),
    ("Invoke API,shop.discover\nPress Seven,Invoke API,${bad_id}", set(), ""),
    ("Invoke API,shop.discover\nPress Seven,Enter Text Direct,${session_token}", set(), ""),
    ("Evaluate,${picked},'shop.discover'\nPress Seven,Invoke API,${picked}\nPress Seven,Invoke API,${bad_id}", set(), ""),
    ("Invoke API,shop.discover\nPress Seven,Invoke API,${bad_id}\nPress Seven,Enter Text Direct,${profile_id}", set(), ""),
    ("Invoke API,shop.logn", {"E0601"}, "API 'logn' not found in collection 'shop'. Did you mean 'login'?"),
    ("Invoke API,${bad_id}", {"E0601"}, "API 'logn' not found in collection 'shop'. Did you mean 'login'?"),
    ("Invoke API,${bad_id},store_as=bad_id", {"E0601"}, "API 'logn' not found in collection 'shop'. Did you mean 'login'?"),
    ("Invoke API,shopp.login", {"E0601"}, "API collection 'shopp' not found. Did you mean 'shop'?"),
    ("Invoke API,shop", {"E0403"}, "Invalid API identifier format: 'shop'"),
], ids=["known", "variable", "defined_during_the_run", "built_from_a_name_defined_during_the_run", "named_by_an_earlier_extract",
    "an_extract_needs_no_elements_row", "an_api_dry_run_cannot_know_may_set_any_extract", "chained_extracts", "unknown_api", "variable_naming_unknown_api", "stored_into_the_variable_it_reads", "unknown_collection", "no_dot"])
def test_an_api_step_must_name_an_api_the_project_defines(project, dry_run, steps, codes, message):
    (project / "api.yaml").write_text(API_FILE)
    (project / "elements.csv").write_text("Element_Name,Element_ID\ngood_id,shop.login\nbad_id,shop.logn\n")
    (project / "modules.csv").write_text(f"module_name,module_step,param_1,param_2\nPress Seven,{steps}\n")
    result = dry_run(project)
    junit = (project / "execution_output" / "junit_output.xml").read_text()
    assert (result.returncode != 0) == bool(codes)
    assert set(re.findall(r'<failure[^>]* code="(\w+)"', junit)) == codes
    assert message in junit
