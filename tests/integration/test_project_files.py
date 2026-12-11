"""optics dry_run on a project folder: it fails what a run would fail and names what to fix, and passes what a run accepts."""
import logging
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
    ("products.csv", b"element_name,price\nmilk,2\n"),
    ("export.csv", b"\xff\xfe\x00binary"),
], ids=["data_file_with_element_name", "binary_csv"])
def test_an_elements_file_resolves_beside_other_csv_files(project, dry_run, name, content):
    (project / "elements.csv").write_text("Element_Name,Element_ID\nSeven,//button[@id='Seven']\n")
    (project / name).write_bytes(content)
    assert dry_run(project).returncode == 0


def test_a_step_without_the_params_its_keyword_needs_fails(project, dry_run):
    (project / "elements.csv").write_text("Element_Name,Element_ID\nSeven,//button[@id='Seven']\n")
    (project / "modules.csv").write_text("module_name,module_step,param_1\nPress Seven,Press Element,\n")
    assert dry_run(project).returncode != 0
    junit = (project / "execution_output" / "junit_output.xml").read_text()
    assert "E0403" in junit
    assert "'element'" in junit


def test_a_later_value_the_run_cannot_use_fails(project, dry_run):
    (project / "elements.csv").write_text("Element_Name,Element_ID\nSeven,//button[@id='Seven'],text=${greeting}\n")
    assert dry_run(project).returncode != 0
    junit = (project / "execution_output" / "junit_output.xml").read_text()
    assert "greeting" in junit


def test_quoted_csv_headers_are_discovered(project, dry_run):
    (project / "test_cases.csv").write_text('"test_case","test_step"\nAdd,Press Seven\n')
    (project / "modules.csv").write_text(
        '"module_name","module_step","param_1"\nPress Seven,Press Element,${Seven}\n'
    )
    (project / "elements.csv").write_text('"Element_Name","Element_ID"\nSeven,//button[@id=\'Seven\']\n')

    result = dry_run(project)

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("filename", ["test_cases.csv", "config.yaml"])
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


@pytest.mark.parametrize("steps", [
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
        ("Call,Invoke API,${loop_api}", "Press Seven,Run Loop,Call,${loop_api},shop.login|shop.discover", "Press Seven,Invoke API,${loop_api}"),
        id="a_run_loop_variable_needs_no_elements_row",
    ),
])
def test_an_api_step_the_run_can_call_passes(project, dry_run, steps):
    result, failures = _dry_run_api_steps(project, dry_run, steps)
    assert result.returncode == 0, result.stderr
    assert failures == []


@pytest.mark.parametrize(("steps", "api_file", "code", "message"), [
    pytest.param(("Press Seven,Invoke API,shop.logn",), API_FILE, "E0601", "API 'logn' not found in collection 'shop'. Did you mean 'login'?", id="unknown_api"),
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


TIMED_API_FILE = """api:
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
            timeout: 5
          expected_result:
            max_ms: 5000
        discover:
          name: Discover
          endpoint: /discover
          request:
            method: GET
          expected_result:
            max_ms: 30000
        search:
          name: Search
          endpoint: /search
          request:
            method: GET
            timeout: 5
          expected_result:
            max_ms: 4999
        status:
          name: Status
          endpoint: /status
          request:
            method: GET
"""


def test_a_max_ms_not_below_the_request_timeout_is_warned_once_and_the_step_passes(project, dry_run, caplog):
    steps = (
        "Press Seven,Invoke API,shop.login",
        "Press Seven,Invoke API,shop.login",
        "Press Seven,Invoke API,shop.discover",
        "Press Seven,Invoke API,shop.search",
    )
    with caplog.at_level(logging.WARNING, logger="optics.execution"):
        result, failures = _dry_run_api_steps(project, dry_run, steps, TIMED_API_FILE)
    assert result.returncode == 0, result.stderr
    assert failures == []
    assert [r.getMessage() for r in caplog.records if r.name == "optics.execution" and r.levelno == logging.WARNING] == [
        "API 'shop.login': expected_result.max_ms of 5000 ms is not below its request.timeout of 5 s,"
        " so a response that stalls that long fails with E0401 before max_ms is checked.",
        "API 'shop.discover': expected_result.max_ms of 30000 ms is not below its default request timeout of 30 s,"
        " so a response that stalls that long fails with E0401 before max_ms is checked.",
    ]


def test_an_api_without_expected_result_passes_the_dry_run_with_no_warning(project, dry_run, caplog):
    with caplog.at_level(logging.WARNING, logger="optics.execution"):
        result, failures = _dry_run_api_steps(project, dry_run, ("Press Seven,Invoke API,shop.status",), TIMED_API_FILE)
    assert result.returncode == 0, result.stderr
    assert failures == []
    assert [r.getMessage() for r in caplog.records if r.name == "optics.execution" and r.levelno == logging.WARNING] == []
