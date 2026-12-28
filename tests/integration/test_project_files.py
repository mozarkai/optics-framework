"""optics dry_run on a project folder: it fails what a run would fail and names what to fix, and passes what a run accepts."""
import json
import threading
import xml.etree.ElementTree as ET  # nosec B405
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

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


def _shop(api: str = "login", base_url: str = "http://127.0.0.1:9", header: str = "X-Tenant: eu", key: str = "api") -> str:
    return f"""{key}:
  collections:
    shop:
      name: Shop
      base_url: {base_url}
      global_headers:
        {header}
      apis:
        {api}:
          name: {api}
          endpoint: /{api}
          request:
            method: GET
"""


def _top_level(text: str) -> str:
    """An API file's definitions moved out from under its first key, to the top level."""
    return "".join(line[2:] + "\n" for line in text.splitlines()[1:])


_HEADER_IN_TWO_CASES = "X-Tenant: eu\n        x-tenant: us"


# A conflict names the two API files in path order.
@pytest.mark.parametrize(("files", "problems"), [
    pytest.param(
        {"elements.csv": "Element_Name,Element_Locator\nSeven,//button[@id='Seven']\n"}, ("Element_ID",),
        id="elements_without_a_locator_column",
    ),
    pytest.param({"api.yaml": "api:\n"}, ("API definitions must be a mapping",), id="api_key_with_no_definitions"),
    pytest.param(
        {"b_shop.yaml": _shop(), "a_shop.yaml": _shop()},
        ("Cannot start: E0503", "API 'shop.login' is defined in a_shop.yaml and b_shop.yaml."),
        id="an_api_defined_in_two_files",
    ),
    pytest.param(
        {"b_shop.yaml": _shop("checkout", base_url="http://127.0.0.1:10"), "a_shop.yaml": _shop()},
        ("Cannot start: E0503", "API collection 'shop' has a different base_url in a_shop.yaml and b_shop.yaml."),
        id="a_collection_with_another_base_url_in_another_file",
    ),
    pytest.param(
        {"b_shop.yaml": _shop("checkout", header="X-Tenant: us"), "a_shop.yaml": _shop()},
        ("Cannot start: E0503", "API collection 'shop' sets global header 'X-Tenant' to different values in a_shop.yaml and b_shop.yaml."),
        id="a_global_header_with_another_value_in_another_file",
    ),
    pytest.param(
        {"b_shop.yaml": _shop("checkout", header="x-tenant: us"), "a_shop.yaml": _shop()},
        ("Cannot start: E0503", "API collection 'shop' sets global header 'x-tenant' to different values in a_shop.yaml and b_shop.yaml."),
        id="a_global_header_spelled_in_another_case_with_another_value",
    ),
    pytest.param(
        {"api.yaml": _shop() + _shop("checkout", base_url="http://127.0.0.1:10", key="apis")},
        ("api.yaml: API collection 'shop' has a different base_url in 'api:' and 'apis:'.",),
        id="a_collection_with_another_base_url_under_another_api_key",
    ),
    pytest.param(
        {"api.yaml": _top_level(_shop()) + _shop("checkout", base_url="http://127.0.0.1:10")},
        ("api.yaml: API collection 'shop' has a different base_url in the top level and 'api:'.",),
        id="a_collection_with_another_base_url_at_the_top_level_and_under_api",
    ),
    pytest.param(
        {"api.yaml": _shop(header=_HEADER_IN_TWO_CASES)},
        ("api.yaml: API collection 'shop' sets global header 'x-tenant' to different values twice in 'api:'.",),
        id="a_global_header_in_two_cases_under_one_api_key",
    ),
    pytest.param(
        {"api.yaml": "apis: [users]\n" + _top_level(_shop(header=_HEADER_IN_TWO_CASES))},
        ("api.yaml: API collection 'shop' sets global header 'x-tenant' to different values twice in the top level.",),
        id="a_global_header_in_two_cases_in_a_file_read_whole",
    ),
])
def test_a_project_file_the_run_cannot_read_as_written_stops_it(project, dry_run, monkeypatch, files, problems):
    # A wider terminal keeps the error panel from wrapping the message this test looks for.
    monkeypatch.setenv("COLUMNS", "400")
    (project / "elements.csv").write_text("Element_Name,Element_ID\nSeven,//button[@id='Seven']\n")
    for name, content in files.items():
        (project / name).write_text(content)
    result = dry_run(project)
    assert result.returncode != 0
    missing = [text for text in (*files, *problems) if text not in result.stderr]
    assert not missing, result.stderr
    assert not (project / "execution_output" / "junit_output.xml").exists()


@pytest.mark.parametrize(("name", "content"), [
    ("products.csv", b"element_name,price\nmilk,2\n"),
    ("export.csv", b"\xff\xfe\x00binary"),
    ("periodic.yaml", b"elements: [Hydrogen, Helium]\napis: [users, orders]\n"),
], ids=["data_file_with_element_name", "binary_csv", "yaml_data_file_with_section_words"])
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


def test_test_cases_run_in_folder_and_file_name_order(project, dry_run):
    (project / "elements.csv").write_text("Element_Name,Element_ID\nSeven,//button[@id='Seven']\n")
    (project / "test_cases.csv").unlink()
    for folder, case in [("account", "login"), ("account", "signup"), ("shop", "cart"), ("shop", "checkout")]:
        (project / folder).mkdir(exist_ok=True)
        (project / folder / f"{case}.csv").write_text(f"test_case,test_step\n{case},Press Seven\n")

    assert dry_run(project).returncode == 0
    junit = ET.parse(project / "execution_output" / "junit_output.xml")  # nosec B314
    assert [case.get("name") for case in junit.iter("testcase")] == ["login", "signup", "cart", "checkout"]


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
_API_FILES = {"api.yaml": API_FILE}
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


def _dry_run_api_steps(project, dry_run, steps: tuple[str, ...], api_files: dict[str, str] = _API_FILES):
    for name, content in api_files.items():
        (project / name).write_text(content)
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


_TOP_LEVEL_API_FILE = _top_level(API_FILE)
_MORE_APIS = """apis:
  collections:
    shop:
      name: Shop
      base_url: http://127.0.0.1:9
      apis:
        checkout:
          name: Checkout
          endpoint: /checkout
          request:
            method: GET
    orders:
      name: Orders
      base_url: http://127.0.0.1:9
      apis:
        list:
          name: List
          endpoint: /orders
          request:
            method: GET
"""


@pytest.mark.parametrize(("api_files", "steps"), [
    pytest.param({"api.yaml": "apis: [users]\n" + _TOP_LEVEL_API_FILE}, ("Press Seven,Invoke API,shop.login",), id="a_list_under_apis_beside_top_level_collections"),
    pytest.param(
        {"api.yaml": "apis:\n  login:\n    name: Sign in\n    endpoint: /login\n" + _TOP_LEVEL_API_FILE},
        ("Press Seven,Invoke API,shop.login",),
        id="api_names_under_apis_beside_top_level_collections",
    ),
    pytest.param(
        {"api.yaml": "apis:\n  global_defaults:\n    timeout: 5\n" + _TOP_LEVEL_API_FILE},
        ("Press Seven,Invoke API,shop.login",),
        id="global_defaults_under_apis_beside_top_level_collections",
    ),
    pytest.param({"api.yaml": "apis: {}\n" + API_FILE}, ("Press Seven,Invoke API,shop.login",), id="an_empty_apis_before_api"),
    pytest.param({"api.yaml": "api:\n" + _TOP_LEVEL_API_FILE}, ("Press Seven,Invoke API,shop.login",), id="no_value_under_api_beside_top_level_collections"),
    pytest.param(
        {"api.yaml": API_FILE + _MORE_APIS},
        ("Press Seven,Invoke API,shop.login", "Press Seven,Invoke API,shop.checkout", "Press Seven,Invoke API,orders.list"),
        id="definitions_split_across_api_and_apis",
    ),
    pytest.param(
        {"a_shop.yaml": _shop(), "b_shop.yaml": _shop("checkout")},
        ("Press Seven,Invoke API,shop.login", "Press Seven,Invoke API,shop.checkout"),
        id="a_collection_split_across_two_files_that_agree",
    ),
])
def test_an_api_file_is_read_wherever_it_holds_definitions(project, dry_run, api_files, steps):
    result, failures = _dry_run_api_steps(project, dry_run, steps, api_files)
    assert (result.returncode, failures) == (0, []), result.stderr


@pytest.mark.parametrize(("steps", "api_files", "code", "message"), [
    pytest.param(("Press Seven,Invoke API,shop.logn",), _API_FILES, "E0601", "API 'logn' not found in collection 'shop'. Did you mean 'login'?", id="unknown_api"),
    pytest.param(("Press Seven,Invoke API,${indirect_typo}",), _API_FILES, "E0601", "API 'logn' not found in collection 'shop'. Did you mean 'login'?", id="variable_holding_inline_typo"),
    pytest.param(
        ("Press Seven,Invoke API,${typo_id},store_as=typo_id",), _API_FILES, "E0601", "API 'logn' not found in collection 'shop'. Did you mean 'login'?",
        id="stored_into_the_variable_it_reads",
    ),
    pytest.param(
        ("Discover,Invoke API,shop.discover", "Press Seven,Execute Module,Discover", "Press Seven,Invoke API,${typo_id}"),
        _API_FILES, "E0601", "API 'logn' not found in collection 'shop'. Did you mean 'login'?",
        id="a_variable_no_step_defines_beside_a_nested_api_call",
    ),
    pytest.param(("Press Seven,Invoke API,shopp.login",), _API_FILES, "E0601", "API collection 'shopp' not found. Did you mean 'shop'?", id="unknown_collection"),
    pytest.param(
        ("Press Seven,Invoke API,shop.login",), {}, "E0601", "API collection 'shop' not found. The project defines no API collections.",
        id="no_api_file",
    ),
    pytest.param(("Press Seven,Invoke API,shop",), _API_FILES, "E0403", "Invalid API identifier format: 'shop'", id="no_dot"),
])
def test_an_api_step_must_name_an_api_the_project_defines(project, dry_run, steps, api_files, code, message):
    result, failures = _dry_run_api_steps(project, dry_run, steps, api_files)
    assert result.returncode != 0
    assert {failure.get("code") for failure in failures} == {code}
    assert any(message in failure.get("message", "") for failure in failures)


class _Shop(BaseHTTPRequestHandler):
    """Answers every request: ``/login`` with a token, any other path with an empty object."""

    def _answer(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = json.dumps({"token": "t-1"} if self.path == "/login" else {}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _answer

    def log_message(self, *args):
        pass


@pytest.fixture
def shop():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Shop)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


# @STORE@, @ENDPOINT@, @AUTH@ and @USER@ are what the request of shop.me sends; shop.broken is invoked by no step.
SHOP_API = """api:
  collections:
    shop:
      name: Shop
      base_url: @BASE@
      global_headers:
        X-Store: "@STORE@"
      apis:
        login:
          name: login
          endpoint: /login
          request:
            method: POST
          expected_result:
            extract:
              token: $.token
        me:
          name: me
          endpoint: "@ENDPOINT@"
          request:
            method: POST
            headers:
              Authorization: "Bearer @AUTH@"
            body:
              user: "@USER@"
        broken:
          name: broken
          endpoint: /broken/${nope}
          request:
            method: GET
"""
SENT = {"@STORE@": "${store_id}", "@ENDPOINT@": "/me", "@AUTH@": "${token}", "@USER@": "${user}"}
LOGIN_THEN_ME = ("Call,Invoke API,shop.login", "Call,Invoke API,shop.me")
EVALUATE_THEN_ME = ("Call,Evaluate,${buyer},'ava'", *LOGIN_THEN_ME)
BRANCH_THEN_ME = ("SetBuyer,Evaluate,${buyer},'ava'", "Call,Condition,True,SetBuyer", *LOGIN_THEN_ME)
BUYER = {"@USER@": "${buyer}"}


@pytest.mark.parametrize(("steps", "sent", "message", "runner"), [
    pytest.param(LOGIN_THEN_ME, {"@AUTH@": "${tokn}"}, "${tokn} is not defined in the project's elements", "test_runner", id="typo_in_a_header"),
    pytest.param(LOGIN_THEN_ME, {"@ENDPOINT@": "/me/${usr}"}, "${usr} is not defined in the project's elements", "test_runner", id="typo_in_the_endpoint"),
    pytest.param(LOGIN_THEN_ME, {"@USER@": "${usr}"}, "${usr} is not defined in the project's elements", "test_runner", id="typo_in_the_body"),
    pytest.param(LOGIN_THEN_ME, {"@STORE@": "${stor_id}"}, "${stor_id} is not defined in the project's elements", "test_runner", id="typo_in_a_collection_header"),
    pytest.param(LOGIN_THEN_ME, {}, None, "test_runner", id="a_name_an_earlier_step_extracts"),
    pytest.param(("Call,Invoke API,shop.me",), {"@AUTH@": "${store_id}"}, None, "test_runner", id="names_in_the_elements_file"),
    pytest.param(("Call,Invoke API,shop.login",), {"@AUTH@": "${tokn}"}, None, "test_runner", id="a_typo_in_an_api_no_step_invokes"),
    pytest.param(
        ("Login,Invoke API,shop.login", "Call,Condition,True,Login", "Call,Invoke API,shop.me"), {}, None, "test_runner",
        id="a_name_only_a_step_dry_run_skips_may_extract",
    ),
    pytest.param(EVALUATE_THEN_ME, BUYER, None, "test_runner", id="a_name_an_evaluate_defines"),
    pytest.param(EVALUATE_THEN_ME, BUYER, None, "pytest", id="a_name_an_evaluate_defines_pytest_runner"),
    pytest.param(BRANCH_THEN_ME, BUYER, None, "test_runner", id="a_name_only_a_condition_branch_defines"),
    pytest.param(BRANCH_THEN_ME, BUYER, None, "pytest", id="a_name_only_a_condition_branch_defines_pytest_runner"),
])
def test_a_dry_run_reads_the_names_an_apis_request_sends_as_the_run_does(tmp_path, cli, shop, steps, sent, message, runner):
    api_file = SHOP_API.replace("@BASE@", shop)
    for placeholder, value in (SENT | sent).items():
        api_file = api_file.replace(placeholder, value)
    (tmp_path / "config.yaml").write_text("driver_sources: []\nelements_sources: []\n")
    (tmp_path / "api.yaml").write_text(api_file)
    (tmp_path / "elements.csv").write_text("Element_Name,Element_ID\nstore_id,7\nuser,ava\n")
    (tmp_path / "test_cases.csv").write_text("test_case,test_step\nShop,Call\n")
    (tmp_path / "modules.csv").write_text("module_name,module_step,param_1,param_2,param_3\n" + "\n".join(steps) + "\n")

    _assert_a_dry_run_and_a_run_agree(tmp_path, cli, runner, message)


def _assert_a_dry_run_and_a_run_agree(folder, cli, runner, message):
    """Both commands fail with ``message`` or, with none, both pass."""
    outcomes = []
    for command in ("dry_run", "execute"):
        result = cli(command, str(folder), "--no-use-printer", "--runner", runner)
        failures = list(ET.parse(folder / "execution_output" / "junit_output.xml").iter("failure"))  # nosec B314
        outcomes.append((command, result.returncode == 0, any(message in f.get("message", "") for f in failures) if message else failures))

    assert outcomes == [(command, False, True) if message else (command, True, []) for command in ("dry_run", "execute")]


@pytest.mark.parametrize(("user", "message"), [
    pytest.param("${user}", None, id="a_name_only_the_device_gives"),
    pytest.param("${usr}", "${usr} is not defined in the project's elements", id="a_typo"),
])
@pytest.mark.parametrize("runner", ["test_runner", "pytest"])
def test_a_dry_run_reads_an_apis_request_with_the_values_of_the_steps_device(tmp_path, cli, chromium, shop, user, message, runner):
    api_file = SHOP_API.replace("@BASE@", shop)
    for placeholder, value in (SENT | {"@AUTH@": "${store_id}", "@USER@": user}).items():
        api_file = api_file.replace(placeholder, value)
    (tmp_path / "config.yaml").write_text(
        "elements_sources: []\ndevices:\n  PH1:\n    driver_sources:\n      - playwright: {enabled: true, capabilities: {headless: true}}\n"
        "    values: {user: ava}\n")
    (tmp_path / "api.yaml").write_text(api_file)
    (tmp_path / "elements.csv").write_text("Element_Name,Element_ID\nstore_id,7\n")
    (tmp_path / "test_cases.csv").write_text("test_case,test_step,device\nShop,Call,PH1\n")
    (tmp_path / "modules.csv").write_text("module_name,module_step,param_1\nCall,Invoke API,shop.me\n")

    _assert_a_dry_run_and_a_run_agree(tmp_path, cli, runner, message)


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


def _dry_run_warnings(project, cli, steps):
    """Each warning ``optics dry_run --output plain`` prints, and each one its JUnit report holds, with ``file_log`` on."""
    (project / "config.yaml").write_text(CONFIG + "file_log: true\n")
    (project / "api.yaml").write_text(TIMED_API_FILE)
    (project / "elements.csv").write_text(ELEMENTS)
    (project / "modules.csv").write_text("module_name,module_step,param_1,param_2,param_3\n" + "\n".join(steps) + "\n")
    result = cli("dry_run", str(project), "--output", "plain")
    report = ET.parse(project / "execution_output" / "junit_output.xml")  # nosec B314
    assert result.returncode == 0, result.stderr
    assert list(report.iter("failure")) == []
    printed = [line.split(": warning: ", 1)[1] for line in result.stdout.splitlines() if ": warning: " in line]
    return printed, [warning.text for warning in report.iter("warning")]


def test_a_max_ms_not_below_the_request_timeout_is_warned_once_and_the_step_passes(project, cli):
    steps = (
        "Press Seven,Invoke API,shop.login",
        "Press Seven,Invoke API,shop.login",
        "Press Seven,Invoke API,shop.discover",
        "Press Seven,Invoke API,shop.search",
    )
    warned = [
        "API 'shop.login': expected_result.max_ms of 5000 ms is not below its request.timeout of 5 s,"
        " so a response that stalls that long fails with E0401 before max_ms is checked.",
        "API 'shop.discover': expected_result.max_ms of 30000 ms is not below its default request timeout of 30 s,"
        " so a response that stalls that long fails with E0401 before max_ms is checked.",
    ]
    assert _dry_run_warnings(project, cli, steps) == (warned, warned)


def test_an_api_without_expected_result_passes_the_dry_run_with_no_warning(project, cli):
    assert _dry_run_warnings(project, cli, ("Press Seven,Invoke API,shop.status",)) == ([], [])


TWO_MODULES = (
    "module_name,module_step,param_1\nPress Seven,Press Element,${Seven}\nPress Eight,Press Element,${Eight}\n"
)
TWO_ELEMENTS = "Element_Name,Element_ID\nSeven,//button[@id='Seven']\nEight,//button[@id='Eight']\n"


@pytest.mark.parametrize("files", [
    pytest.param({"test_cases.csv": "test_case,test_step,test_step_2\nAdd,Press Seven,Press Eight\n"},
                 id="test_step_2_column"),
    pytest.param({"test_cases.csv": "test_case,test_step,Test Step 2\nAdd,Press Seven,Press Eight\n"},
                 id="test_step_2_written_with_spaces"),
    pytest.param({"test_cases.csv": "test_case,test_step_2,test_step\nAdd,Press Seven,Press Eight\n"},
                 id="test_step_2_written_before_test_step"),
    pytest.param({"modules.csv": "module_name,module_step\nPress Seven,Press Element,${Seven}\n"
                                 "Press Eight,Press Element,${Eight}\n"}, id="params_past_the_header"),
    pytest.param({"modules.csv": TWO_MODULES.replace("param_1", "param1")}, id="param1_column"),
    pytest.param({"modules.csv": TWO_MODULES.replace("param_1", "Param 1")}, id="param_1_written_with_a_space"),
    pytest.param({"modules.csv": TWO_MODULES.replace("param_1", "Param-1")}, id="param_1_written_with_a_hyphen"),
    pytest.param({"test_cases.csv": "test_case,test_step,,\nAdd,Press Seven,Press Eight,\n"},
                 id="a_step_under_a_padded_header"),
    pytest.param({"modules.csv": "module_name,module_step,,\nPress Seven,Press Element,${Seven},\n"
                                 "Press Eight,Press Element,${Eight},\n"}, id="a_param_under_a_padded_header"),
    pytest.param({"elements.csv": TWO_ELEMENTS.replace("Element_Name,Element_ID", "Element Name,Element ID")},
                 id="element_id_written_with_a_space"),
    pytest.param({"catalog.csv": "label,price,price\nmilk,2,3\n"}, id="an_unrelated_csv_with_two_headers_as_one"),
])
def test_every_cell_of_a_project_file_is_read(project, dry_run, files):
    (project / "test_cases.csv").write_text("test_case,test_step\nAdd,Press Seven\nAdd,Press Eight\n")
    (project / "modules.csv").write_text(TWO_MODULES)
    (project / "elements.csv").write_text(TWO_ELEMENTS)
    for name, content in files.items():
        (project / name).write_text(content)

    result = dry_run(project)

    assert result.returncode == 0, result.stderr
    case = ET.parse(project / "execution_output" / "junit_output.xml").find(".//testcase[@name='Add']")  # nosec B314
    assert [kw.get("name") for kw in case.findall("kw")] == ["Press Seven", "Press Eight"], "every step, in file order"


FIX_THE_FILE = "Correct the value in config.yaml or in the test files."
SAVE_AS_UTF_8 = "Save it as UTF-8 CSV, then re-run."


@pytest.mark.parametrize(("name", "content", "problem", "hint"), [
    pytest.param("test_cases.csv", "test_case,test_step\nAdd,Press Seven\n,Press Eight\n",
                 'row 3 has steps but no test_case (first step: "Press Eight")', FIX_THE_FILE, id="blank_test_case"),
    pytest.param("modules.csv", "module_name,module_step,param_1\nPress Seven,Press Element,${Seven}\n,Press Element,${Eight}\n",
                 'row 3 has a step but no module_name (step: "Press Element")', FIX_THE_FILE, id="blank_module_name"),
    pytest.param("modules.csv", "module_name,module_step,param_1\nPress Seven,Press Element,${Seven}\nPress Seven,,${Eight}\n",
                 "row 3 has params but no module_step", FIX_THE_FILE, id="blank_module_step"),
    pytest.param("elements.csv", TWO_ELEMENTS.replace("\nEight,", "\n,"),
                 "row 3 holds a locator but no Element_Name", FIX_THE_FILE, id="blank_element_name"),
    pytest.param("modules.csv", "module_name,module_step,Param-1,param_1\nPress Seven,Press Element,${Seven},\n",
                 'has two columns named "Param-1" and "param_1" (columns 3 and 4)', FIX_THE_FILE, id="two_headers_that_name_one_column"),
    pytest.param("test_cases.csv", "test_case,test_step,Test_Step\n",
                 'has two columns named "test_step" and "Test_Step" (columns 2 and 3)', FIX_THE_FILE, id="two_step_headers_with_no_rows"),
    pytest.param("elements.csv", "element_name,element_id,Element_ID\n",
                 'has two columns named "element_id" and "Element_ID" (columns 2 and 3)', FIX_THE_FILE, id="two_locator_headers_with_no_rows"),
    pytest.param("error_definitions.csv", "error_code,match_string,MATCH_STRING\n",
                 'has two columns named "match_string" and "MATCH_STRING" (columns 2 and 3)',
                 FIX_THE_FILE, id="two_error_definition_headers_with_no_rows"),
    pytest.param("elements.csv", "Element_Name,Element_ID\nSeven,//a\ncaf\u00e9,//b\n".encode("latin-1"), "is not UTF-8 text",
                 SAVE_AS_UTF_8, id="elements_that_are_not_utf_8"),
    pytest.param("error_definitions.csv", b"error_code,match_string\nE1,\x00\n", "holds a NUL byte",
                 SAVE_AS_UTF_8, id="error_definitions_with_a_nul_byte"),
])
def test_a_project_csv_that_would_drop_a_cell_stops_the_run(project, dry_run, monkeypatch, name, content, problem, hint):
    monkeypatch.setenv("COLUMNS", "400")
    (project / "elements.csv").write_text(TWO_ELEMENTS)
    (project / name).write_bytes(content if isinstance(content, bytes) else content.encode())

    result = dry_run(project)

    assert result.returncode != 0
    assert "Cannot start: E0503" in result.stderr
    assert f"{name} {problem}" in result.stderr
    assert hint in result.stderr, "every loader shows the hint"
    assert "${Eight}" not in result.stderr, "a param's value is not repeated"
    assert "@id='Eight'" not in result.stderr, "a locator is not repeated"
    assert not (project / "execution_output" / "junit_output.xml").exists()
