"""optics dry_run on a project folder: it fails what a run would fail and names what to fix, and passes what a run accepts."""
import xml.etree.ElementTree as ET  # nosec B405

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


@pytest.mark.parametrize("filename", ["test_cases.csv", "modules.csv", "elements.csv", "config.yaml"])
def test_project_files_can_have_an_uppercase_extension(project, dry_run, cli, filename):
    (project / "elements.csv").write_text("Element_Name,Element_ID\nSeven,//button[@id='Seven']\n")
    path = project / filename
    content = path.read_bytes()
    path.unlink()
    path.with_suffix(path.suffix.upper()).write_bytes(content)

    result = dry_run(project)

    assert result.returncode == 0, result.stderr

    generated = cli("generate", str(project))
    assert generated.returncode == 0, generated.stderr
    source = (project / "generated" / "Tests" / "test_generated.py").read_text(encoding="utf-8")
    assert "def test_add(" in source
    assert "optics.press_element(" in source
    assert "//button[@id='Seven']" in source


def test_a_dry_run_opens_no_device(project, dry_run):
    (project / "config.yaml").write_text("""driver_sources:
  - ble:
      enabled: true
      capabilities:
        platform: ios
        frame: {width: 1170, height: 2532}
        serial: NOT-PLUGGED-IN
elements_sources:
  - camera_screenshot:
      enabled: true
      capabilities:
        camera_index: 97
""")
    (project / "elements.csv").write_text("Element_Name,Element_ID\nSeven,Seven\n")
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
              next_api: $.next
              session_token: $.token
"""
# A run gives next_api and api their values; projects keep a row with a placeholder for them.
ELEMENTS = (
    "Element_Name,Element_ID\n"
    "good_id,shop.login\n"
    "typo_id,shop.logn\n"
    "next_api,TBD\n"
    "api,TBD\n"
    "suffix,login\n"
    "bad_suffix,logn\n"
    "indirect_good,shop.${suffix}\n"
    "indirect_typo,shop.${bad_suffix}\n"
    "indirect_dynamic,shop.${dyn_suffix}\n"
    "dyn_suffix,TBD\n"
)


def _dry_run_api_steps(project, dry_run, steps: tuple[str, ...], api_file: str = API_FILE):
    if api_file:
        (project / "api.yaml").write_text(api_file)
    (project / "elements.csv").write_text(ELEMENTS)
    (project / "modules.csv").write_text("module_name,module_step,param_1,param_2,param_3\n" + "\n".join(steps) + "\n")
    result = dry_run(project)
    failures = list(ET.parse(project / "execution_output" / "junit_output.xml").iter("failure"))  # nosec B314
    return result, failures


@pytest.mark.parametrize(("api_file", "problem"), [
    pytest.param(
        API_FILE.replace("method: GET", "method: 5", 1),
        "api.collections.shop.apis.login.request.method: Input should be a valid string (got 5)",
        id="a_field_of_the_wrong_type",
    ),
    pytest.param("api:\n", "the API definitions must be a mapping", id="an_api_key_with_no_definitions"),
])
def test_an_api_file_the_project_cannot_read_stops_the_run_before_any_step(project, dry_run, api_file, problem):
    (project / "api.yaml").write_text(api_file)
    (project / "modules.csv").write_text("module_name,module_step,param_1\nPress Seven,Invoke API,shop.login\n")
    result = dry_run(project)
    shown = "".join(result.stderr.translate(dict.fromkeys(map(ord, "│╭╮╰╯─"))).split())
    assert result.returncode != 0
    assert "Cannotstart:E0501" in shown
    assert "".join(f"Invalid API data structure in {project / 'api.yaml'}: {problem}".split()) in shown
    assert "Fixitinapi.yaml,thenre-run." in shown
    assert not (project / "execution_output" / "junit_output.xml").exists()


@pytest.mark.parametrize("steps", [
    pytest.param(("Press Seven,Invoke API,shop.login",), id="known"),
    pytest.param(("Press Seven,Invoke API,${good_id}",), id="variable"),
    pytest.param(("Press Seven,Invoke API,${indirect_good}",), id="variable_holding_inline_variable"),
    pytest.param(("Press Seven,Invoke API,api_identifier=${indirect_good}",), id="named_variable_holding_inline_variable"),
    pytest.param(
        ("Pick,Evaluate,${dyn_suffix},'login'", "Press Seven,Execute Module,Pick", "Press Seven,Invoke API,${indirect_dynamic}"),
        id="variable_holding_inline_variable_defined_in_nested_module",
    ),
    pytest.param(("Press Seven,Evaluate,${name},'login'", "Press Seven,Invoke API,shop.${name}"), id="built_from_a_name_defined_during_the_run"),
    pytest.param(("Press Seven,Invoke API,shop.discover", "Press Seven,Enter Text Direct,${session_token}"), id="an_extract_needs_no_elements_row"),
    pytest.param(
        ("Press Seven,Evaluate,${picked},'shop.discover'", "Press Seven,Invoke API,${picked}", "Press Seven,Enter Text Direct,${session_token}"),
        id="an_api_dry_run_cannot_know_may_set_any_extract",
    ),
    pytest.param(
        ("Press Seven,Invoke API,shop.discover", "Press Seven,Invoke API,${next_api}", "Press Seven,Enter Text Direct,${profile_id}"),
        id="chained_extracts",
    ),
    pytest.param(
        ("Discover,Invoke API,shop.discover", "Press Seven,Execute Module,Discover", "Press Seven,Invoke API,${next_api}"),
        id="defined_in_a_module_execute_module_runs",
    ),
    pytest.param(
        ("Discover,Invoke API,shop.discover", "Press Seven,Run Loop,Discover,1", "Press Seven,Invoke API,${next_api}"),
        id="defined_in_a_module_run_loop_runs",
    ),
    pytest.param(
        ("Call,Invoke API,${api}", "Press Seven,Run Loop,Call,${api},shop.login|shop.discover", "Press Seven,Invoke API,${api}"),
        id="a_run_loop_variable",
    ),
    pytest.param(
        ("Call,Invoke API,${loop_api}", "Press Seven,Run Loop,Call,${loop_api},shop.login|shop.discover", "Press Seven,Invoke API,${loop_api}"),
        id="a_run_loop_variable_needs_no_elements_row",
    ),
    pytest.param(
        ("Pick,Evaluate,${api},'shop.login'", "Press Seven,Condition,1 == 1,Pick", "Press Seven,Invoke API,${api}"),
        id="defined_in_a_module_condition_runs",
    ),
])
def test_an_api_step_the_run_can_call_passes(project, dry_run, steps):
    result, failures = _dry_run_api_steps(project, dry_run, steps)
    assert result.returncode == 0, result.stderr
    assert failures == []


@pytest.mark.parametrize(("steps", "api_file", "code", "message"), [
    pytest.param(("Press Seven,Invoke API,shop.logn",), API_FILE, "E0601", "API 'logn' not found in collection 'shop'. Did you mean 'login'?", id="unknown_api"),
    pytest.param(("Press Seven,Invoke API,${typo_id}",), API_FILE, "E0601", "API 'logn' not found in collection 'shop'. Did you mean 'login'?", id="variable_naming_unknown_api"),
    pytest.param(("Press Seven,Invoke API,${indirect_typo}",), API_FILE, "E0601", "API 'logn' not found in collection 'shop'. Did you mean 'login'?", id="variable_holding_inline_typo"),
    pytest.param(
        ("Press Seven,Invoke API,${typo_id},store_as=typo_id",), API_FILE, "E0601", "API 'logn' not found in collection 'shop'. Did you mean 'login'?",
        id="stored_into_the_variable_it_reads",
    ),
    pytest.param(
        ("Discover,Invoke API,shop.discover", "Press Seven,Execute Module,Discover", "Press Seven,Invoke API,${typo_id}"),
        API_FILE, "E0601", "API 'logn' not found in collection 'shop'. Did you mean 'login'?",
        id="a_variable_no_step_defines_beside_a_nested_api_call",
    ),
    pytest.param(("Press Seven,Invoke API,shopp.login",), API_FILE, "E0601", "API collection 'shopp' not found. Did you mean 'shop'?", id="unknown_collection"),
    pytest.param(
        ("Press Seven,Invoke API,shop.login",), "", "E0601", "API collection 'shop' not found. The project defines no API collections.",
        id="no_api_file",
    ),
    pytest.param(("Press Seven,Invoke API,shop",), API_FILE, "E0403", "Invalid API identifier format: 'shop'", id="no_dot"),
])
def test_an_api_step_must_name_an_api_the_project_defines(project, dry_run, steps, api_file, code, message):
    result, failures = _dry_run_api_steps(project, dry_run, steps, api_file)
    assert result.returncode != 0
    assert {failure.get("code") for failure in failures} == {code}
    assert any(message in failure.get("message", "") for failure in failures)
